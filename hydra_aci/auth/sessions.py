"""``LoginOrchestrator`` -- the Task 9 auth-gated-site login seam.

Drives an authenticated login flow on a site that gates content behind a
login form, without ever letting a plaintext secret cross the Head 5/Head 6
boundary as *data*:

* Non-secret fields (e.g. ``username``) are located via
  :meth:`~hydra_aci.heads.head5_camouflage.BiometricCamouflage.
  adaptive_locate` and typed via
  :meth:`~hydra_aci.heads.head5_camouflage.BiometricCamouflage.human_type`.
* Secret fields (e.g. ``password``) are addressed only by an opaque
  :class:`~hydra_aci.heads.head6_vault.SecretHandle`. This module builds an
  :class:`~hydra_aci.heads.head6_vault.InjectionDescriptor` from the handle
  and calls :meth:`~hydra_aci.heads.head5_camouflage.BiometricCamouflage.
  execute_injection`, which is the only place the plaintext value is
  resolved (inside Head 5, immediately before typing it) -- this module
  never receives, logs, or stores it.
* After a successful login, cookies are captured via
  :meth:`~hydra_aci.heads.head6_vault.SecurityVault.isolate_cookies` and
  *promoted*: the composed cookie header is stored back into the vault as a
  ``placement="cookie"`` secret scoped to ``domain``/``session_id``, and
  :meth:`~hydra_aci.heads.head6_vault.SecurityVault.use_credentials` mints a
  domain-locked :class:`~hydra_aci.heads.head6_vault.RequestSigner` bound to
  that scope. Callers can then use the signer's ``sign_headers(url)`` to make
  authenticated direct API calls without re-driving the browser login.

Task 9b adds :meth:`LoginOrchestrator.login_wizard`, which drives the same
mechanics across a *multi-page* login (e.g. a username page, then a password
page, then an optional 2FA page) -- each page is one ``step``: its fields are
located/filled via the identical H5/H6 seam ``login`` uses, then a control is
clicked to advance to the next step, until a typed failure, an optional step
is (correctly) absent, or the final step's post-login check succeeds. A
step's one-time 2FA field may be a :class:`TotpField` instead of a plain
value/:class:`~hydra_aci.heads.head6_vault.SecretHandle`: it references a
Head-6-vaulted TOTP *seed*, and the wizard derives the current RFC 6238 code
(reusing :meth:`hydra_aci.heads.head7_router.HitlRouter.generate_totp`) just
before typing it -- the seed and the derived code are never returned, logged,
or held past the instant needed to re-vault the code as its own short-lived
handle, which then rides the same handle -> ``execute_injection`` path as any
other secret field.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import secrets
import time as _time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..heads.head6_vault import InjectionDescriptor, SecretHandle
from ..heads.head7_router import HitlRouter

#: Strips a page's markup down to what it SAYS, for the pages that cannot be
#: asked for `innerText` (a non-browser page double, a closing context). Script
#: and style bodies go first: a login form whose inline JS carries the string
#: "Your password is invalid!" has not said it.
_SCRIPT_BODY_RE = re.compile(r"(?is)<(script|style)\b.*?</\1\s*>")
_TAG_RE = re.compile(r"(?s)<[^>]+>")


@dataclass(frozen=True)
class TotpField:
    """Marks a wizard-step field whose value is a derived TOTP code.

    ``seed_handle`` is an opaque :class:`~hydra_aci.heads.head6_vault.
    SecretHandle` referencing a base32 TOTP seed stored in Head 6 -- never
    the seed itself, and never a plaintext one-time code. See
    :meth:`LoginOrchestrator._derive_totp_code_handle` for how a fresh code
    is derived and re-vaulted immediately before typing.
    """

    seed_handle: SecretHandle


class LoginOrchestrator:
    """Drives an authenticated login flow across Head 5, Head 6, and the FSM.

    Composes:

    * :class:`hydra_aci.heads.head5_camouflage.BiometricCamouflage` for
      human-like typing/navigation/clicking, and
      :meth:`~hydra_aci.heads.head5_camouflage.BiometricCamouflage.
      execute_injection` for secret DOM writes.
    * :class:`hydra_aci.heads.head6_vault.SecurityVault` for secret storage
      (:class:`~hydra_aci.heads.head6_vault.SecretHandle` minting) and
      post-login cookie/session capture + cookie->API promotion.
    * :class:`hydra_aci.runtime.orchestrator.HydraOrchestrator` (via
      :meth:`~hydra_aci.runtime.orchestrator.HydraOrchestrator.
      enter_challenge`) for recording ``CHALLENGE`` FSM transitions when a
      login flow surfaces an MFA/CAPTCHA gate. Wiring the actual challenge
      *detection* into this seam is Task 9b (the H7 page-interaction
      migration); this orchestrator only stores the optional collaborator
      for that future wave.
    """

    def __init__(self, orchestrator: Any = None) -> None:
        """Create a :class:`LoginOrchestrator`.

        Args:
            orchestrator: Optional
                :class:`hydra_aci.runtime.orchestrator.HydraOrchestrator`
                (or ``RuntimeOrchestrator`` alias) instance used to apply
                ``LifecycleEvent.CHALLENGE``/``READY``/etc. transitions via
                its ``enter_challenge``/``enter_probe`` methods when a login
                flow needs to record FSM state. Optional so callers that
                only need the redaction-safe result shape (e.g. tests) can
                omit it.
        """
        self._orchestrator = orchestrator

    async def login(
        self,
        session: Dict[str, Any],
        page: Any,
        domain: str,
        credentials: Any,
        camouflage: Any,
        vault: Any,
        session_id: str,
    ) -> Dict[str, Any]:
        """Drive a login flow for *domain* and report a redaction-safe outcome.

        Args:
            session: The mutable session mapping (mirrors the shape used by
                :func:`hydra_aci.auth_replay.replay_auth_pattern`). If a
                dict, a redaction-safe ``login_succeeded``/``login_failed``
                event (domain + field roles only, never a value) is appended
                to ``session["events"]``.
            page: Live Playwright page (or engine-equivalent), already
                navigated to the login form.
            domain: The normalized site domain the login targets. Used to
                scope the promoted post-login credential.
            credentials: A mapping of field role (e.g. ``"username"``,
                ``"password"``) to either a plaintext non-secret value or an
                opaque :class:`~hydra_aci.heads.head6_vault.SecretHandle`
                for secret fields. This orchestrator never holds a secret's
                plaintext value -- only ``camouflage.execute_injection``
                (inside Head 5) resolves a handle, and only for the instant
                it takes to type it.
            camouflage: A
                :class:`hydra_aci.heads.head5_camouflage.BiometricCamouflage`
                instance.
            vault: A :class:`hydra_aci.heads.head6_vault.SecurityVault`
                instance.
            session_id: The mounted session id (used for handle/cookie
                scoping).

        Returns:
            A redaction-safe dict shaped::

                {
                    "success": bool,
                    "cookies_captured": bool,
                    "promoted_signer": Optional[RequestSigner],
                }

            Never raises -- any failure (unlocatable form field, wrong
            credentials, no post-login cookies) is reported via
            ``success=False`` rather than an exception, and never includes a
            plaintext secret value.
        """
        result: Dict[str, Any] = {
            "success": False,
            "cookies_captured": False,
            "promoted_signer": None,
        }
        credentials = credentials or {}

        # FORM-14: a login whose password lives on the NEXT page is not a
        # single-page login, and driving it as one types the password into
        # whatever field IS here. Detected from the live DOM before anything
        # is filled -- see `_multi_page_login_steps`.
        wizard_steps = await self._multi_page_login_steps(page, credentials)
        if wizard_steps is not None:
            self._record_event(
                session, "login_multi_page_detected", domain, steps=len(wizard_steps)
            )
            return await self.login_wizard(
                session, page, domain, wizard_steps, camouflage, vault, session_id
            )

        try:
            filled = await self._fill_credentials(
                page, credentials, camouflage, vault, domain=domain, session_id=session_id
            )
        except Exception:
            self._record_event(session, "login_failed", domain, reason="fill_failed")
            return result

        if not filled:
            self._record_event(session, "login_failed", domain, reason="no_matching_fields")
            return result

        # What the page looked like BEFORE the submit. Without it the post-login
        # check cannot tell "logged in" from "never left the login page" -- see
        # `_login_succeeded`.
        before = await self._page_state(page)

        try:
            submitted = await self._submit_form(page, camouflage)
        except Exception:
            self._record_event(session, "login_failed", domain, reason="submit_error")
            return result

        if not submitted:
            self._record_event(session, "login_failed", domain, reason="submit_not_located")
            return result

        if not await self._login_succeeded(page, before=before):
            self._record_event(session, "login_failed", domain, reason="post_login_check_failed")
            return result

        result["success"] = True
        self._record_event(session, "login_succeeded", domain, fields=list(credentials.keys()))

        cookies: Any = None
        try:
            cookies = await vault.isolate_cookies(page, session_id)
        except Exception:
            cookies = None

        if cookies:
            result["cookies_captured"] = True
            try:
                result["promoted_signer"] = self._promote_cookies_to_signer(
                    vault, cookies, domain, session_id
                )
            except Exception:
                result["promoted_signer"] = None

        return result

    async def login_wizard(
        self,
        session: Dict[str, Any],
        page: Any,
        domain: str,
        steps: List[Dict[str, Any]],
        camouflage: Any,
        vault: Any,
        session_id: str,
    ) -> Dict[str, Any]:
        """Drive a MULTI-PAGE login flow (username page -> password page ->
        optional 2FA page -> ...) and report a redaction-safe outcome.

        Each entry in *steps* describes one page of the flow::

            {
                "name": "username",           # optional; used to tag events
                "fields": {"username": "..."},  # same shape as `login`'s `credentials`
                "advance": "next",             # role/name of the control to
                                                # click to move on (default "login")
                "advance_role": "button",      # default "button"
                "optional": False,             # if True, an absent field set
                                                # (e.g. no 2FA prompt for this
                                                # account) is skipped rather
                                                # than treated as a failure
            }

        Each step reuses the exact single-page mechanics :meth:`login` uses:
        :meth:`_fill_credentials` (H5 ``adaptive_locate``/``human_type`` for
        plain fields, the H6 handle -> H5 ``execute_injection`` seam for
        secret fields and :class:`TotpField` values) then :meth:`_submit_form`
        to click the step's advance control. A step transition is *detected*
        implicitly: the next step's fields must be locatable on whatever page
        the previous step's submit produced, so a login that silently failed
        to advance (e.g. wrong credentials leaving the same page displayed)
        surfaces as that next step's ``"...:no_matching_fields"``/fill error
        rather than a false success. The final step's advance click is the
        flow's actual submit, after which the same post-login check and
        cookie -> signer promotion :meth:`login` uses applies.

        Returns the same ``{success, cookies_captured, promoted_signer}``
        shape as :meth:`login` (plus a ``failed_step`` key, only present on
        failure, naming the step -- never a value -- that stopped the flow).
        Never raises, and never surfaces a plaintext secret or TOTP code.
        """
        result: Dict[str, Any] = {
            "success": False,
            "cookies_captured": False,
            "promoted_signer": None,
        }

        if not steps:
            self._record_event(session, "login_failed", domain, reason="no_steps")
            return result

        # The post-login check compares against the page as it stood before the
        # LAST advance click -- the one that is this flow's actual submit. Seeded
        # here so a flow whose every step is an absent optional still has a
        # before-state to be judged against (it will have moved nothing, which
        # is exactly the right verdict).
        before = await self._page_state(page)

        for index, step in enumerate(steps):
            name = str(step.get("name") or f"step{index + 1}")
            fields = step.get("fields") or {}
            optional = bool(step.get("optional", False))
            # ``advance`` is a control name, or -- for a flow whose steps were
            # DERIVED rather than written by hand (see
            # `_retry_as_multi_page_login`) -- an ordered, bounded list of what
            # that control might be called. "Next"/"Continue"/"Sign in" are the
            # same button on three different sites.
            raw_advance = step.get("advance", "login")
            advance_targets: List[str] = (
                [str(name) for name in raw_advance]
                if isinstance(raw_advance, (list, tuple))
                else [str(raw_advance)]
            ) or ["login"]
            advance_role = str(step.get("advance_role", "button"))

            if optional:
                # Check the step's screen is even showing *before* filling
                # anything -- crucially, before any Head-6 resolution (e.g.
                # deriving a TOTP code from a seed) that a genuinely-absent
                # optional step (e.g. 2FA not required for this account)
                # would otherwise trigger for no reason.
                try:
                    present = await self._step_fields_present(page, fields, camouflage)
                except Exception:
                    present = False
                if not present:
                    self._record_event(session, "wizard_step_skipped", domain, step=name)
                    continue

            try:
                filled = await self._fill_credentials(
                    page, fields, camouflage, vault, domain=domain, session_id=session_id
                )
            except Exception:
                result["failed_step"] = name
                self._record_event(session, "login_failed", domain, reason=f"{name}:fill_failed")
                return result

            if not filled:
                if optional:
                    self._record_event(session, "wizard_step_skipped", domain, step=name)
                    continue
                result["failed_step"] = name
                self._record_event(
                    session, "login_failed", domain, reason=f"{name}:no_matching_fields"
                )
                return result

            before = await self._page_state(page)
            try:
                advanced = False
                for advance_target in advance_targets:
                    advanced = await self._submit_form(
                        page, camouflage, target_name=advance_target, role=advance_role
                    )
                    if advanced:
                        break
            except Exception:
                result["failed_step"] = name
                self._record_event(session, "login_failed", domain, reason=f"{name}:advance_error")
                return result

            if not advanced:
                result["failed_step"] = name
                self._record_event(
                    session, "login_failed", domain, reason=f"{name}:advance_not_located"
                )
                return result

            self._record_event(session, "wizard_step_completed", domain, step=name)

        if not await self._login_succeeded(page, before=before):
            result["failed_step"] = "post_login_check"
            self._record_event(session, "login_failed", domain, reason="post_login_check_failed")
            return result

        result["success"] = True
        self._record_event(session, "login_succeeded", domain, steps=len(steps))

        cookies: Any = None
        try:
            cookies = await vault.isolate_cookies(page, session_id)
        except Exception:
            cookies = None

        if cookies:
            result["cookies_captured"] = True
            try:
                result["promoted_signer"] = self._promote_cookies_to_signer(
                    vault, cookies, domain, session_id
                )
            except Exception:
                result["promoted_signer"] = None

        return result

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    #: Roles a first page of a multi-page login asks for on its own. A page
    #: showing one of these and NO password field is the shape of "step 1",
    #: and is not the shape of anything else Hydra fills in.
    _IDENTIFIER_ROLES = ("username", "email", "login", "identifier")

    #: What the control that advances step 1 is actually called, in the order
    #: worth trying. Bounded on purpose: four clicks at most, then the flow
    #: fails honestly rather than hunting the page.
    _ADVANCE_CANDIDATES = ("next", "continue", "sign in", "submit")

    #: The one selector that identifies a password box on any page anywhere.
    _PASSWORD_FIELD_SELECTOR = 'input[type="password"]'

    async def _multi_page_login_steps(
        self,
        page: Any,
        credentials: Any,
    ) -> Optional[List[Dict[str, Any]]]:
        """FORM-14. Derive `login_wizard` steps when *page* is step 1 of a
        MULTI-PAGE login, or return ``None`` to leave the single-page path
        exactly as it is.

        ``login_wizard`` implemented username -> password -> optional-2FA
        flows completely and had ZERO production callers: a repo-wide grep
        found it named only by its own docstring and its own tests. The
        capability existed and nothing on earth could reach it. This is what
        reaches it, and it lives inside ``login`` -- the one production entry
        point -- so every caller gets it rather than one call site getting it
        and the next orphan being created beside it.

        THE DETECTION IS A STRICT DOM PROBE, DELIBERATELY, AND IT RUNS FIRST.
        Not `adaptive_locate`: it used to score an ``<input>`` +20 for matching
        the target ROLE alone with zero name similarity and had no minimum
        score, so on a page whose only field is a username box it returned that
        box for ``"password"`` -- measured. Asking it "is there a password field
        here?" therefore always answered yes, and driving a two-page login as a
        one-page login would type the password into the username field and
        submit it. (SW-iframe-nameblind closed that hole at the scorer: the role
        bonus is now a tie-break on a NAME match, never a match on its own.)
        This probe stays strict regardless: absence has to be established by
        something that can actually say "absent", and a fuzzy name scorer's miss
        is still a "did not score", not a "not there".

        Both halves are required: the page shows an identifier-like field AND
        no password field. A page with neither is not a login at all.
        """
        if not isinstance(credentials, dict) or not credentials:
            return None
        identifier_role = next(
            (role for role in self._IDENTIFIER_ROLES if role in credentials), None
        )
        if identifier_role is None or "password" not in credentials:
            return None

        if not callable(getattr(page, "query_selector_all", None)) and not callable(
            getattr(page, "query_selector", None)
        ):
            # No DOM to probe (a non-Playwright page double). Absence cannot be
            # established, so nothing is claimed and the shipped path runs.
            return None
        if await self._query_one(page, self._PASSWORD_FIELD_SELECTOR) is not None:
            return None  # a usable password box is right here; this is one page
        if await self._query_one(page, self._field_selector(identifier_role)) is None:
            return None  # no identifier field either -- not a login step

        steps: List[Dict[str, Any]] = [
            {
                "name": identifier_role,
                "fields": {identifier_role: credentials[identifier_role]},
                "advance": self._ADVANCE_CANDIDATES,
            },
            {
                "name": "password",
                "fields": {"password": credentials["password"]},
                "advance": ("login", "sign in", "submit", "continue"),
            },
        ]
        # Any further roles the caller supplied (a TOTP field, a PIN) become
        # OPTIONAL trailing steps: absent means "this account was not asked",
        # which login_wizard already skips without resolving the secret.
        for role, value in credentials.items():
            if role in {identifier_role, "password"}:
                continue
            steps.append(
                {
                    "name": role,
                    "fields": {role: value},
                    "advance": ("verify", "submit", "continue", "login"),
                    "optional": True,
                }
            )

        return steps

    @staticmethod
    def _field_selector(field_role: str) -> str:
        """A REAL CSS selector for a credential field's role.

        `execute_injection` locates via ``page.wait_for_selector(selector_hint)``
        -- its docstring says so and its code does it -- but `_fill_credentials`
        was passing the bare role name (``"password"``) as that hint. ``password``
        is not a selector, so every secret field on every real page raised
        "Timeout ... waiting for locator(\"password\")" and every
        `hydra_auth_connect` login failed with ``fill_failed``. MEASURED live at
        baseline against the-internet.herokuapp.com/login, and identical with
        this change stashed, so it is pre-existing and not a regression.
        """
        role = (field_role or "").strip().lower()
        if role in {"password", "pass", "passwd"}:
            return 'input[type="password"]'
        if role in {"totp", "otp", "2fa", "code", "mfa"}:
            return (
                'input[autocomplete="one-time-code"], input[name*="otp" i], '
                'input[id*="otp" i], input[name*="code" i], input[id*="code" i]'
            )
        # Sanitised to an attribute-safe token: a role is a short identifier,
        # never a quoted string, and a selector built from unvalidated text is
        # a syntax error at best.
        safe = re.sub(r"[^A-Za-z0-9_-]", "", role) or "text"
        return (
            f'input[name="{safe}"], input[id="{safe}"], '
            f'input[name*="{safe}" i], input[id*="{safe}" i]'
        )

    async def _step_fields_present(
        self,
        page: Any,
        fields: Dict[str, Any],
        camouflage: Any,
    ) -> bool:
        """Return whether every field in *fields* is currently locatable on
        *page*, without filling or resolving anything.

        Used only to decide whether an ``optional`` wizard step's screen is
        actually showing -- checked *before* :meth:`_fill_credentials` so a
        genuinely-absent optional step (e.g. no 2FA prompt for this account)
        is skipped without ever resolving a secret or deriving a TOTP code
        for a field that will not be typed into anything.
        """
        if not fields:
            return False
        for field_role in fields:
            element = await camouflage.adaptive_locate(page, field_role, "input")
            if element is None:
                return False
        return True

    async def _fill_credentials(
        self,
        page: Any,
        credentials: Dict[str, Any],
        camouflage: Any,
        vault: Any,
        *,
        domain: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> bool:
        """Fill every credential field; return ``False`` without raising if a
        non-secret field cannot be located (the sole non-exceptional failure
        signal this helper reports -- everything else propagates so the
        caller can classify the failure)."""

        for field_role, value in credentials.items():
            if isinstance(value, TotpField):
                value = self._derive_totp_code_handle(
                    vault,
                    value.seed_handle,
                    domain=domain or "",
                    session_id=session_id or "",
                )

            if isinstance(value, SecretHandle):
                descriptor = InjectionDescriptor(
                    handle_id=value.handle_id,
                    # A REAL CSS selector -- `execute_injection` feeds this
                    # straight to `page.wait_for_selector`. See `_field_selector`
                    # for the measured consequence of passing the role name.
                    selector_hint=self._field_selector(value.field_role or field_role),
                    field_role=value.field_role or field_role,
                )
                # Never resolved here -- execute_injection resolves the
                # handle to plaintext internally, inside Head 5, immediately
                # before typing it.
                await camouflage.execute_injection(page, descriptor, vault)
                continue

            # Strict selector FIRST, adaptive fallback second. `adaptive_locate`
            # has no minimum score -- an `<input>` earns +20 for matching the
            # target role alone -- so it returns SOME input for any field role
            # on any page with a form. Conventionally-named fields (which is
            # nearly all of them) now resolve exactly; the fuzzy path is
            # unchanged for the rest.
            element = await self._query_one(page, self._field_selector(field_role))
            if element is None:
                element = await camouflage.adaptive_locate(page, field_role, "input")
            if element is None:
                return False
            await camouflage.human_type(element, str(value), is_secret=False)
        return True

    @staticmethod
    async def _query_one(page: Any, selector: str) -> Any:
        """First VISIBLE element matching *selector*, or ``None``.

        Visibility is the question actually being asked. A two-step login that
        keeps step 2 in the DOM behind ``display:none`` has a password input
        that exists and cannot be typed into; treating "present" as "usable"
        makes Hydra fill a hidden field and submit an empty one. Never raises,
        and returns ``None`` on any page double that cannot be queried, so a
        caller falls back rather than inventing an answer.
        """
        query_all = getattr(page, "query_selector_all", None)
        if callable(query_all):
            try:
                elements = await query_all(selector)
            except Exception:  # noqa: BLE001 - a failed probe falls back
                return None
            fallback = None
            for element in elements or []:
                is_visible = getattr(element, "is_visible", None)
                if not callable(is_visible):
                    return element
                try:
                    if await is_visible():
                        return element
                except Exception:  # noqa: BLE001
                    fallback = fallback or element
            return fallback
        query = getattr(page, "query_selector", None)
        if not callable(query):
            return None
        try:
            return await query(selector)
        except Exception:  # noqa: BLE001 - a failed probe falls back
            return None

    async def _submit_form(
        self,
        page: Any,
        camouflage: Any,
        *,
        target_name: str = "login",
        role: str = "button",
    ) -> bool:
        """Click a submit/advance control via Head 5's human click primitive.

        *target_name*/*role* default to the single-page login's ``"login"``
        button so existing single-page callers are unaffected;
        :meth:`login_wizard` passes each step's own advance control (e.g.
        ``"next"``) so the same helper drives every page of a multi-step
        flow.

        Returns ``False`` (without raising) when the control cannot be
        located -- ``human_move_and_click`` raises a plain ``Exception`` in
        that case, which is the one exception this helper is expected to
        translate into a bool rather than let propagate as an unhandled
        error class.
        """
        try:
            await camouflage.human_move_and_click(page, target_name=target_name, role=role)
        except Exception:
            return False
        return True

    #: How long the post-login check waits for the submit's navigation to
    #: land, and how often it re-asks. BOUNDED: this runs unattended, and a
    #: login that has not moved the page in five seconds has not moved it.
    _POST_LOGIN_SETTLE_SECONDS = 5.0
    _POST_LOGIN_POLL_SECONDS = 0.25

    #: URL shapes that name the sign-in screen itself. The shipped check was the
    #: single substring "login"; these are the same word as the rest of the web
    #: spells it. MEASURED, plain HTTP, no credentials: `appleid.apple.com/sign-in`
    #: (200), `signin.aws.amazon.com/signin` (400) and `slack.com/signin` (403)
    #: contain no "login", so the shipped check reported every one of them as a
    #: logged-in session -- on the UNTOUCHED page, on the first poll, before the
    #: submit's navigation could possibly have landed. Matched on host+path only:
    #: a genuine landing page carrying `?next=/login` HAS left the sign-in screen.
    _LOGIN_URL_TOKENS = ("login", "log-in", "signin", "sign-in", "sign_in", "authenticate")

    #: Path/query WORDS that name the refusal (`/account/error`,
    #: `?error=access_denied`, `/status/401`). Matched as whole words, not
    #: substrings: `/settings` is not "denied" and `/invalidate` is not
    #: "invalid". KNOWN LIMIT, stated rather than hidden -- a site whose genuine
    #: post-login landing page is literally named one of these (an error-tracking
    #: product's `/error` view) is reported as not-logged-in. That is the cheap
    #: error: Hydra serves nothing instead of answering from a refusal page.
    _ERROR_URL_WORDS = frozenset({
        "error", "denied", "failed", "failure", "invalid",
        "unauthorized", "unauthorised", "forbidden", "401", "403",
    })

    #: What a site says when it refuses a login, in words that mean nothing else.
    #: Checked against the text the page GAINED -- never the whole page, because
    #: "invalid" sitting in the form's own validation template is not a verdict on
    #: this attempt. Deliberately free of generic phrasing ("try again", "no
    #: account"): these refuse even a login that navigated away, and a genuine
    #: login thrown away here is a worse outcome than the bug this closes.
    _REFUSAL_PHRASES = (
        "password is invalid", "username is invalid", "email is invalid",
        "invalid password", "invalid username", "invalid email",
        "invalid credentials", "invalid login", "invalid user",
        "incorrect password", "incorrect username", "incorrect email",
        "incorrect credentials", "wrong password", "wrong username",
        "login failed", "log in failed", "sign in failed", "sign-in failed",
        "authentication failed", "failed to log in", "failed to sign in",
        "could not log you in", "couldn't log you in", "unable to log in",
        "unable to sign in", "account not found", "user not found",
        "access denied", "permission denied", "unauthorized", "unauthorised",
        "too many attempts", "too many failed", "account is locked",
        "account has been locked", "temporarily locked",
        "session expired", "session has expired",
        "please log in", "please sign in", "you must log in", "you must login",
    )

    #: Weaker refusal evidence, admissible ONLY when the page did not navigate.
    #: When a submit leaves you exactly where you were, whatever the page just
    #: gained is its answer to that submit. When it navigated somewhere new, the
    #: same word may be furniture on the landing page ("2 failed builds", a "Try
    #: again" button on a dashboard widget), and a genuine login must not be
    #: thrown away for it.
    _REFUSAL_WORDS = (
        "invalid", "incorrect", "denied", "failed", "failure",
        "unauthori", "forbidden", "not recognized", "not recognised",
        "try again", "do not match", "don't match", "did not match",
        "does not match", "doesn't match", "no account", "went wrong",
    )

    async def _login_succeeded(self, page: Any, *, before: Dict[str, str]) -> bool:
        """Whether the submit produced anything that can be called a session.

        WHAT THIS CAN AND CANNOT PROVE, because a guard that overstates itself
        is the thing being fixed here. Nothing observable at this seam
        distinguishes "authenticated" from "landed somewhere that is not
        obviously a refusal": only reading back a known protected resource
        proves a session, and this function is handed a page and nothing else.
        So it is deliberately a NEGATIVE predicate. It can refuse confidently,
        and the most it can ever assert is "the page moved and nothing about
        where it moved to contradicts a login". `login()` promotes the browser's
        cookies into a `RequestSigner` on the strength of this answer, so the
        cost of the two errors is not symmetric: a false success manufactures a
        credential out of an anonymous session and spends it unattended.

        Three things must hold, and the shipped check tested none of them:

        * THE PAGE MOVED. Silence is not evidence. The shipped check answered
          from the URL alone, so on any site spelling it "sign-in" it returned
          True on its first poll against the untouched form -- see
          `_LOGIN_URL_TOKENS` for the measured list.
        * IT DID NOT LAND ON THE REFUSAL. `/account/error` is not a session, and
          neither is a 401 body.
        * THE PAGE DID NOT SAY NO. The site's own words about this attempt --
          the text it GAINED, via the notion `ActionExecutor` already owns for
          exactly this question -- outrank any URL.

        The shipped check also accepted the literal fixture string
        ``PROTECTED_OK``. Its only producer anywhere on earth is this repo's own
        `benchmarks/refapp/server.py`; no site emits it, and a page under
        someone else's control asserting it is not evidence. It is gone. The
        refapp still passes on its real behaviour: its login 302s to /protected,
        which moves the URL.

        Head 5's ``human_move_and_click`` sends a raw mouse click; it does not
        wait for the navigation that click causes, so this still polls, bounded,
        rather than asking once -- MEASURED live on the-internet.herokuapp.com
        and on a two-page flow that had genuinely reached "Welcome to the Secure
        Area" by the time anyone looked.

        Args:
            page: The live page, just after the submit/advance click.
            before: The `_page_state` snapshot taken immediately BEFORE that
                click. Required, not optional: a post-login check with nothing
                to compare against is the defect this replaces.
        """
        deadline = _time.monotonic() + self._POST_LOGIN_SETTLE_SECONDS
        while True:
            after = await self._page_state(page)
            verdict = self._post_submit_verdict(before, after)
            if verdict is False:
                return False
            if verdict is True:
                if not self._url_names_the_login_screen(after["url"]):
                    return True
                # The URL still names the sign-in screen. The shipped check
                # refused exactly here and that is kept; the one thing that can
                # overturn it is the sign-in form itself being gone, which a
                # single-page app that logs in without navigating does show.
                if await self._query_one(page, self._PASSWORD_FIELD_SELECTOR) is None:
                    return True

            if _time.monotonic() >= deadline:
                return False
            await asyncio.sleep(self._POST_LOGIN_POLL_SECONDS)

    @classmethod
    def _post_submit_verdict(
        cls,
        before: Dict[str, str],
        after: Dict[str, str],
    ) -> Optional[bool]:
        """``False`` refused, ``True`` moved on, ``None`` nothing happened yet.

        ``None`` is not a failure -- it is the honest answer while the click's
        navigation is still in flight, and it keeps the caller polling.
        """
        before_url = str((before or {}).get("url") or "")
        after_url = str((after or {}).get("url") or "")
        before_text = str((before or {}).get("text") or "")
        after_text = str((after or {}).get("text") or "")

        # A page that cannot be read is not a page that moved. Without this, a
        # context closing under the check reads as "the text changed (to
        # nothing)" and a dead tab becomes a logged-in session; and with no
        # baseline to compare against there is nothing to conclude from either.
        if not after_url and not after_text:
            return None
        if not before_url and not before_text:
            return None

        navigated = bool(after_url) and after_url != before_url
        if not navigated and after_text == before_text:
            return None

        if cls._url_names_a_refusal(after_url):
            return False

        gained = cls._text_gained(before_text, after_text)
        if any(phrase in gained for phrase in cls._REFUSAL_PHRASES):
            return False
        if not navigated and any(word in gained for word in cls._REFUSAL_WORDS):
            return False
        return True

    @staticmethod
    def _text_gained(before_text: str, after_text: str) -> str:
        """The bounded run of text the page GAINED, lowercased.

        Reuses `ActionExecutor._changed_text_segment` -- the repo already owns
        "what did this page say in answer to the submit", written for this exact
        banner ("Your password is invalid!") -- rather than growing a second
        notion of it here. Imported inside the function: `hydra_aci.auth` is
        imported by `mcp_engine` alongside `action_executor`, and a module-level
        edge between them would be a cycle waiting for an import order to expose
        it. A failure to import must never decide a login, so it falls back to
        the whole new page, which is stricter, not looser.
        """
        try:
            from ..action_executor import ActionExecutor

            segment = ActionExecutor._changed_text_segment(
                {"text": before_text}, {"text": after_text}
            )
        except Exception:  # noqa: BLE001 - never let an import decide a login
            segment = after_text
        return str(segment or "").lower()

    @classmethod
    def _url_names_the_login_screen(cls, url: str) -> bool:
        """Whether *url*'s host+path still names the sign-in screen.

        The query is dropped first: a genuine landing page carrying
        ``?next=/login`` has left the sign-in screen, and the shipped check --
        which read the whole URL -- called that a failure.
        """
        host_and_path = str(url or "").split("?", 1)[0].split("#", 1)[0].lower()
        return bool(host_and_path) and any(
            token in host_and_path for token in cls._LOGIN_URL_TOKENS
        )

    @classmethod
    def _url_names_a_refusal(cls, url: str) -> bool:
        """Whether *url* itself names the refusal, by whole word.

        Whole words, so ``/invalidate-cache`` and ``/settings`` are not read as
        a refused login, while ``/account/error`` and ``?error=access_denied``
        are. The whole URL is searched: OAuth reports its refusal in the query.
        """
        words = re.split(r"[^a-z0-9]+", str(url or "").lower())
        return any(word in cls._ERROR_URL_WORDS for word in words)

    async def _page_state(self, page: Any) -> Dict[str, str]:
        """A comparable snapshot of what the page IS: its url and what it says.

        Never raises and never returns ``None``: an unreadable page yields empty
        strings, which compare equal to the next unreadable snapshot and so read
        as "nothing moved" -- the safe answer, not an invented one.
        """
        try:
            url = str(getattr(page, "url", "") or "")
        except Exception:  # noqa: BLE001 - a page being torn down still answers ""
            url = ""
        return {"url": url, "text": await self._page_text(page)}

    @staticmethod
    async def _page_text(page: Any) -> str:
        """What the page visibly says, normalised and bounded.

        Prefers the same `JS_VISIBLE_TEXT_SNAPSHOT` the action path uses (body
        ``innerText``, capped at 12k, script and style bodies excluded by the
        browser itself). Falls back to stripping `content()` for pages that
        cannot run JS -- a non-browser page double, a context being torn down.
        """
        evaluate = getattr(page, "evaluate", None)
        if callable(evaluate):
            try:
                from ..action_executor import JS_VISIBLE_TEXT_SNAPSHOT

                value = evaluate(JS_VISIBLE_TEXT_SNAPSHOT)
                if inspect.isawaitable(value):
                    value = await value
            except Exception:  # noqa: BLE001 - fall back to the markup
                value = None
            if isinstance(value, str) and value.strip():
                return " ".join(value.split())

        content_fn = getattr(page, "content", None)
        if callable(content_fn):
            try:
                body = await content_fn()
            except Exception:  # noqa: BLE001
                body = ""
            if isinstance(body, str) and body:
                return " ".join(_TAG_RE.sub(" ", _SCRIPT_BODY_RE.sub(" ", body)).split())
        return ""

    def _promote_cookies_to_signer(
        self,
        vault: Any,
        cookies: Any,
        domain: str,
        session_id: str,
    ) -> Optional[Any]:
        """Promote captured browser cookies into a domain-locked ``RequestSigner``.

        The composed ``Cookie`` header value is stored back into the vault as
        a scoped, ``placement="cookie"`` secret (never returned to the
        caller as plaintext) and a signer bound to that scope is minted via
        ``vault.use_credentials`` -- reusing Head 6's existing scope
        enforcement rather than inventing a parallel one. Subsequent direct
        API calls can call ``signer.sign_headers(url)`` to attach the
        cookie without re-driving the browser login.
        """

        pairs = []
        for cookie in cookies or []:
            if not isinstance(cookie, dict):
                continue
            name = cookie.get("name")
            if not name:
                continue
            pairs.append(f"{name}={cookie.get('value', '')}")

        if not pairs:
            return None

        cookie_header = "; ".join(pairs)
        key_name = f"__promoted_cookie__:{session_id}"
        vault.set_secret(
            key_name,
            cookie_header,
            domain=domain,
            session=session_id,
            scope={"placement": "cookie"},
        )
        del cookie_header

        return vault.use_credentials(
            {"domain": domain, "session": session_id},
            lambda signer: signer,
        )

    def _derive_totp_code_handle(
        self,
        vault: Any,
        seed_handle: SecretHandle,
        *,
        domain: str,
        session_id: str,
    ) -> SecretHandle:
        """Derive a fresh RFC 6238 TOTP code from a Head-6-vaulted seed and
        return an opaque :class:`~hydra_aci.heads.head6_vault.SecretHandle`
        for the *code* -- never the seed, never the code itself.

        The seed is resolved via ``vault.resolve_handle`` -- the same
        Head-6-only seam ``BiometricCamouflage.execute_injection`` uses to
        resolve any other secret -- and the code is generated by reusing
        Head 7's existing RFC 6238 implementation
        (:meth:`hydra_aci.heads.head7_router.HitlRouter.generate_totp`)
        rather than re-deriving the algorithm here. Both the seed and the
        derived code are local variables deleted immediately after the code
        is re-vaulted under a fresh, session-scoped key; only the resulting
        handle -- safe to embed in an ``InjectionDescriptor``, a log line, or
        a trace -- is returned, so it can ride the exact same handle ->
        ``execute_injection`` path as any other secret field.
        """
        seed = vault.resolve_handle(seed_handle)
        try:
            code = HitlRouter(vault=vault).generate_totp(seed)
        finally:
            del seed

        try:
            key_name = f"__wizard_totp_code__:{session_id}:{secrets.token_urlsafe(8)}"
            vault.set_secret(
                key_name,
                code,
                domain=domain,
                session=session_id,
                scope={"placement": "totp_code"},
            )
        finally:
            del code

        return vault.secret_handle(
            key_name, domain=domain, field_role="totp", session=session_id
        )

    @staticmethod
    def _record_event(session: Any, event: str, domain: str, **extra: Any) -> None:
        if not isinstance(session, dict):
            return
        entry = {"source": "auth", "event": event, "domain": domain}
        entry.update(extra)
        session.setdefault("events", []).append(entry)
