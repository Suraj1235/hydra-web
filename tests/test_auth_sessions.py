"""Tests for hydra_aci.auth.sessions.LoginOrchestrator (Task 9).

``LoginOrchestrator.login`` drives a login flow across Head 5
(``BiometricCamouflage``) and Head 6 (``SecurityVault``) without a real
browser. A real Playwright/camoufox browser is not reliably available in
this test environment (no headless-browser fixture exists anywhere else in
this suite for Head 5/6 unit tests either -- see ``tests/test_vault_hardening.py``
and ``tests/test_head_pair_contracts.py``, which also drive H5/H6 against
``MagicMock``/fake pages rather than a real browser), so these tests drive
the orchestrator against a hermetic, deterministic ``FakeLoginPage`` modeled
on the refapp ``/login`` flow (username/password form, a session cookie set
on success, and a protected-content marker) instead.

``BiometricCamouflage.execute_injection`` itself is still a Task 9 Wave 0
``NotImplementedError`` contract stub (implemented in
``hydra_aci/heads/head5_camouflage.py``, which is out of scope for this
change). ``_ContractCamouflage`` below is a thin test double that implements
*exactly* the documented Wave 0 contract for that one method (resolve the
handle via ``vault.resolve_handle``, then type it via the real
``human_type(..., is_secret=True)``) so these tests exercise the real
``adaptive_locate``/``human_type``/``human_move_and_click`` code paths for
everything else, and never hand-wave the secret-handling seam under test.
"""

from __future__ import annotations

import base64
import os
from typing import Any, Dict, List, Optional

import pytest

from hydra_aci.auth import LoginOrchestrator
from hydra_aci.auth.sessions import TotpField
from hydra_aci.heads.head5_camouflage import BiometricCamouflage
from hydra_aci.heads.head6_vault import SecretHandle, SecurityVault
from hydra_aci.heads.head7_router import HitlRouter


CANARY = "HYDRA_LOGIN_ORCHESTRATOR_CANARY"


def _vault(tmp_path, password: str = CANARY) -> SecurityVault:
    vault = SecurityVault(storage_path=str(tmp_path / "vault.json"))
    vault.set_secret("password", password, domain="example.com")
    return vault


class _ContractCamouflage(BiometricCamouflage):
    """Implements ``execute_injection`` per its documented Wave 0 contract.

    Real production behavior lives in ``hydra_aci/heads/head5_camouflage.py``
    (out of scope here); this double fulfils the same contract -- resolve
    the handle inside Head 5, type it with ``human_type(is_secret=True)``,
    never log/return/store the plaintext -- purely so ``LoginOrchestrator``
    can be exercised end to end without a real browser.
    """

    def __init__(self) -> None:
        super().__init__()
        # Speed up the (randomized, but bounded) per-character typing delay
        # in the real `human_type` so these tests stay fast and hermetic.
        self.wpm = 100_000

    async def execute_injection(self, page, descriptor, vault) -> None:
        handle = SecretHandle(handle_id=descriptor.handle_id, field_role=descriptor.field_role)
        secret_val = vault.resolve_handle(handle)
        try:
            # EXACTLY what the production `execute_injection` does: resolve
            # `selector_hint` through `page.wait_for_selector`. This double
            # used to hand the hint to `adaptive_locate` as if it were a NAME,
            # which is the misreading that let `_fill_credentials` ship a bare
            # role name as the hint -- so every secret field on every real page
            # raised `Timeout ... waiting for locator("password")` and every
            # `hydra_auth_connect` login failed with `fill_failed`. A double
            # that models the contract wrongly cannot catch a caller breaking it.
            element = await page.wait_for_selector(descriptor.selector_hint, timeout=5000)
            if element is None:
                raise RuntimeError(f"could not locate field for {descriptor.selector_hint!r}")
            await self.human_type(element, secret_val, is_secret=True)
        finally:
            del secret_val


class _FakeElement:
    """A fake DOM element supporting the Head 5 primitives used in a login."""

    def __init__(self, box: Dict[str, float]):
        self.value = ""
        self._box = box

    async def focus(self) -> None:
        return None

    async def type(self, char: str) -> None:
        self.value += char

    async def press(self, key: str) -> None:
        if key == "Backspace":
            self.value = self.value[:-1]

    async def bounding_box(self) -> Dict[str, float]:
        return dict(self._box)

    async def click(self) -> None:
        return None


class _FakeHandle:
    def __init__(self, element: Optional[_FakeElement]):
        self._element = element

    def as_element(self) -> Optional[_FakeElement]:
        return self._element


def _element_for_selector(
    by_name: Dict[str, _FakeElement], selector: str
) -> Optional[_FakeElement]:
    """Resolve a CSS selector against a name-keyed fake page.

    The real `page.wait_for_selector` matches a selector; these doubles are
    keyed by field name. `LoginOrchestrator._field_selector` builds selectors
    out of the field's own name (``input[name="code"], ...``) or its type
    (``input[type="password"]``), so the field name appearing in the selector
    text is a faithful-enough stand-in -- and, unlike passing the raw name to
    `adaptive_locate`, it FAILS when the caller passes something that is not a
    selector at all, which is the whole point.
    """
    lowered = (selector or "").lower()
    for name in sorted(by_name, key=len, reverse=True):
        if name.lower() in lowered:
            return by_name[name]
    return None


class _FakeMouse:
    def __init__(self, page: "_FakeLoginPage"):
        self._page = page

    async def move(self, x: float, y: float, **kwargs: object) -> None:
        return None

    # **kwargs: the real signature is Mouse.click(x, y, *, button, click_count,
    # delay). This double was narrower than the API it stands for.
    async def click(self, x: float, y: float, **kwargs: object) -> None:
        await self._page._click_at(x, y)


class _FakeContext:
    def __init__(self) -> None:
        self._cookies: List[Dict[str, Any]] = []

    async def cookies(self, url: Optional[str] = None) -> List[Dict[str, Any]]:
        return list(self._cookies)

    async def add_cookies(self, cookies: List[Dict[str, Any]]) -> None:
        self._cookies.extend(cookies)


class _FakeLoginPage:
    """A hermetic double of a refapp-style ``/login`` page.

    Supports exactly the surface real ``BiometricCamouflage`` needs:
    ``evaluate_handle``/``evaluate`` (for ``adaptive_locate``), ``mouse``
    (for ``human_move_and_click``), and ``context.cookies()``/
    ``add_cookies()`` (for ``SecurityVault.isolate_cookies``/
    ``restore_cookies``). Mirrors the refapp flow: a correct
    ``demo``/``<password>`` submission sets a ``refapp_session`` cookie and
    flips the page to a "protected" URL/marker; anything else leaves the
    login page in place.
    """

    def __init__(
        self,
        *,
        has_form: bool = True,
        valid_username: str = "demo",
        valid_password: str = CANARY,
    ):
        self.url = "https://example.com/login"
        self._valid_username = valid_username
        self._valid_password = valid_password
        self._submitted = False
        self.mouse = _FakeMouse(self)
        self.context = _FakeContext()

        self._by_name: Dict[str, _FakeElement] = {}
        if has_form:
            self.username_el = _FakeElement({"x": 0, "y": 0, "width": 100, "height": 20})
            self.password_el = _FakeElement({"x": 0, "y": 100, "width": 100, "height": 20})
            self.submit_el = _FakeElement({"x": 0, "y": 200, "width": 100, "height": 20})
            self._by_name = {
                "username": self.username_el,
                "password": self.password_el,
                "login": self.submit_el,
            }

    async def evaluate_handle(self, js_code: str, args: List[str]):
        target_name = str(args[0] if args else "").strip().lower()
        return _FakeHandle(self._by_name.get(target_name))

    async def evaluate(self, js_code: str, handle: "_FakeHandle" = None) -> bool:
        return handle is not None and handle.as_element() is not None

    async def wait_for_selector(self, selector: str, timeout: float = 0):
        return _element_for_selector(self._by_name, selector)

    async def query_selector(self, selector: str):
        return _element_for_selector(self._by_name, selector)

    async def content(self) -> str:
        if (
            self._submitted
            and self._by_name.get("username")
            and self._by_name["username"].value == self._valid_username
            and self._by_name["password"].value == self._valid_password
        ):
            return "<html>PROTECTED_OK</html>"
        return "<html>login failed</html>"

    async def _click_at(self, x: float, y: float) -> None:
        submit = self._by_name.get("login")
        if submit is None:
            return
        box = submit._box
        if box["x"] <= x <= box["x"] + box["width"] and box["y"] <= y <= box["y"] + box["height"]:
            await self._submit()

    async def _submit(self) -> None:
        self._submitted = True
        username = self._by_name.get("username")
        password = self._by_name.get("password")
        if (
            username is not None
            and password is not None
            and username.value == self._valid_username
            and password.value == self._valid_password
        ):
            self.url = "https://example.com/protected"
            self.context._cookies = [
                {"name": "refapp_session", "value": "tok-abc123", "domain": "example.com", "path": "/"}
            ]


@pytest.mark.asyncio
async def test_login_fills_username_and_secret_handle_then_reports_success(tmp_path):
    vault = _vault(tmp_path)
    handle = vault.secret_handle("password", domain="example.com", field_role="password")
    camouflage = _ContractCamouflage()
    orchestrator = LoginOrchestrator()
    page = _FakeLoginPage()

    session: dict = {}
    result = await orchestrator.login(
        session,
        page,
        "example.com",
        {"username": "demo", "password": handle},
        camouflage,
        vault,
        "session-1",
    )

    assert result["success"] is True
    assert result["cookies_captured"] is True
    signer = result["promoted_signer"]
    assert signer is not None

    # The promoted signer authenticates a *direct* (non-browser) API call.
    headers = signer.sign_headers("https://example.com/protected")
    assert "refapp_session=tok-abc123" in headers.get("Cookie", "")

    # No shape returned by login() -- or the mutated session -- may ever
    # contain the plaintext secret.
    assert CANARY not in str(result)
    assert CANARY not in str(session)
    assert session["events"][-1]["event"] == "login_succeeded"
    assert CANARY not in str(session["events"])


@pytest.mark.asyncio
async def test_login_reports_failure_without_raising_on_wrong_credentials(tmp_path):
    vault = _vault(tmp_path)
    handle = vault.secret_handle("password", domain="example.com", field_role="password")
    camouflage = _ContractCamouflage()
    orchestrator = LoginOrchestrator()
    # The vault holds CANARY, but the page only accepts a different password
    # -- simulates a login attempt with the wrong credentials.
    page = _FakeLoginPage(valid_password="not-the-canary")

    result = await orchestrator.login(
        {},
        page,
        "example.com",
        {"username": "demo", "password": handle},
        camouflage,
        vault,
        "session-2",
    )

    assert result["success"] is False
    assert result["cookies_captured"] is False
    assert result["promoted_signer"] is None
    assert CANARY not in str(result)


@pytest.mark.asyncio
async def test_login_never_resolves_the_secret_when_no_form_is_present(tmp_path):
    """Credentials passed to login() must be handles for secret fields, and
    when the form can't even be located, the handle must never be resolved
    -- login() has no other way to keep the value from H6 in that path."""
    vault = _vault(tmp_path)
    handle = vault.secret_handle("password", domain="example.com", field_role="password")
    assert isinstance(handle, SecretHandle)

    camouflage = _ContractCamouflage()
    orchestrator = LoginOrchestrator()
    page = _FakeLoginPage(has_form=False)

    result = await orchestrator.login(
        {},
        page,
        "example.com",
        {"username": "demo", "password": handle},
        camouflage,
        vault,
        "session-3",
    )

    assert result["success"] is False
    assert result["promoted_signer"] is None
    assert CANARY not in str(result)


# ----------------------------------------------------------------------
# Task 9b: multi-step login wizard (``LoginOrchestrator.login_wizard``)
# ----------------------------------------------------------------------
#
# ``_FakeWizardPage`` extends the ``_FakeLoginPage`` pattern above to a
# MULTI-PAGE flow: username screen -> password screen -> optional 2FA
# screen -> protected. Crucially, each screen's fields/controls are only
# present in the fake page's element table while that screen is showing --
# exactly like a real multi-page form -- so the wizard's "next step's
# fields must be locatable" transition detection is exercised against a
# real state change (the screen only advances when the *current* screen's
# value was actually correct) rather than a static always-present fixture.

def _totp_seed() -> str:
    """A fresh random base32 TOTP seed (never a fixed/test-vector secret)."""
    return base64.b32encode(os.urandom(10)).decode("ascii")


def _totp_codes_near_now(seed: str, window: int = 1) -> List[str]:
    """All TOTP codes valid for *seed* within *window* RFC-6238 steps of the
    current wall-clock time.

    ``LoginOrchestrator._derive_totp_code_handle`` deliberately derives a
    *fresh* code from the seed at the moment it fills the 2FA field (see
    ``hydra_aci/auth/sessions.py``) rather than reusing a code computed
    earlier by the test -- that is the correct design, since a real 2FA
    backend only ever accepts a code generated close to submission time.
    But it means a test that freezes a single expected code at *setup* time
    (via ``HitlRouter().generate_totp(seed)``) and hands it to the fake page
    as the one-and-only accepted value is racing the wall clock: if the
    30-second step counter ticks over between that precomputation and the
    orchestrator's own later derivation, the two codes genuinely differ and
    the (real) login legitimately fails -- an intermittent flake that has
    nothing to do with production correctness. Real TOTP verifiers avoid
    exactly this hazard by validating against a small window of neighboring
    steps (RFC 6238 §5.2 recommends tolerating clock/latency skew), so this
    hermetic fake page does the same instead of an unrealistically strict
    single-value compare.
    """
    import time
    from unittest.mock import patch

    router = HitlRouter()
    now = time.time()
    codes = []
    for offset in range(-window, window + 1):
        with patch("time.time", return_value=now + offset * 30):
            codes.append(router.generate_totp(seed))
    return codes


class _FakeWizardPage:
    """Hermetic double of a 2-3 page login flow (username -> password ->
    optional 2FA), mirroring the refapp-style single-page ``_FakeLoginPage``
    above but gating each step's fields/controls behind a ``screen`` state
    machine so a step only advances once its own value is correct."""

    def __init__(
        self,
        *,
        valid_username: str = "demo",
        valid_password: str = CANARY,
        require_2fa: bool = False,
        valid_code: Optional[str] = None,
        valid_codes: Optional[List[str]] = None,
    ):
        self.url = "https://example.com/login"
        self._valid_username = valid_username
        self._valid_password = valid_password
        self._require_2fa = require_2fa
        self._valid_code = valid_code
        self._valid_codes = valid_codes
        self.mouse = _FakeMouse(self)
        self.context = _FakeContext()
        self.screen = "username"

        self.username_el = _FakeElement({"x": 0, "y": 0, "width": 100, "height": 20})
        self.next_el = _FakeElement({"x": 0, "y": 20, "width": 100, "height": 20})
        self.password_el = _FakeElement({"x": 0, "y": 100, "width": 100, "height": 20})
        self.login_el = _FakeElement({"x": 0, "y": 120, "width": 100, "height": 20})
        self.code_el = _FakeElement({"x": 0, "y": 200, "width": 100, "height": 20})
        self.verify_el = _FakeElement({"x": 0, "y": 220, "width": 100, "height": 20})

        self._screens: Dict[str, Dict[str, _FakeElement]] = {
            "username": {"username": self.username_el, "next": self.next_el},
            "password": {"password": self.password_el, "login": self.login_el},
            "2fa": {"code": self.code_el, "verify": self.verify_el},
        }

    @property
    def _by_name(self) -> Dict[str, _FakeElement]:
        return self._screens.get(self.screen, {})

    async def evaluate_handle(self, js_code: str, args: List[str]):
        target_name = str(args[0] if args else "").strip().lower()
        return _FakeHandle(self._by_name.get(target_name))

    async def evaluate(self, js_code: str, handle: "_FakeHandle" = None) -> bool:
        return handle is not None and handle.as_element() is not None

    async def wait_for_selector(self, selector: str, timeout: float = 0):
        return _element_for_selector(self._by_name, selector)

    async def query_selector(self, selector: str):
        return _element_for_selector(self._by_name, selector)

    async def content(self) -> str:
        return "<html>PROTECTED_OK</html>" if self.screen == "protected" else "<html>login</html>"

    async def _click_at(self, x: float, y: float) -> None:
        for name, el in self._by_name.items():
            box = el._box
            if box["x"] <= x <= box["x"] + box["width"] and box["y"] <= y <= box["y"] + box["height"]:
                if name in ("next", "login", "verify"):
                    await self._advance(name)
                return

    async def _advance(self, control: str) -> None:
        if self.screen == "username" and control == "next":
            if self.username_el.value == self._valid_username:
                self.screen = "password"
            # else: wrong username -- stays on the username screen.
        elif self.screen == "password" and control == "login":
            if self.password_el.value == self._valid_password:
                self.screen = "2fa" if self._require_2fa else "protected"
                if self.screen == "protected":
                    self._finish()
            # else: wrong password -- stays on the password screen.
        elif self.screen == "2fa" and control == "verify":
            code_ok = (self._valid_code is not None and self.code_el.value == self._valid_code) or (
                self._valid_codes is not None and self.code_el.value in self._valid_codes
            )
            if code_ok:
                self.screen = "protected"
                self._finish()
            # else: wrong/missing code -- stays on the 2FA screen.

    def _finish(self) -> None:
        self.url = "https://example.com/protected"
        self.context._cookies = [
            {"name": "refapp_session", "value": "tok-wizard-1", "domain": "example.com", "path": "/"}
        ]


@pytest.mark.asyncio
async def test_login_wizard_completes_two_step_login_and_promotes_signer(tmp_path):
    vault = _vault(tmp_path)
    handle = vault.secret_handle("password", domain="example.com", field_role="password")
    camouflage = _ContractCamouflage()
    orchestrator = LoginOrchestrator()
    page = _FakeWizardPage()

    steps = [
        {"name": "username", "fields": {"username": "demo"}, "advance": "next"},
        {"name": "password", "fields": {"password": handle}, "advance": "login"},
    ]

    session: dict = {}
    result = await orchestrator.login_wizard(
        session, page, "example.com", steps, camouflage, vault, "wizard-session-1"
    )

    assert result["success"] is True
    assert result["cookies_captured"] is True
    signer = result["promoted_signer"]
    assert signer is not None

    headers = signer.sign_headers("https://example.com/protected")
    assert "refapp_session=tok-wizard-1" in headers.get("Cookie", "")

    step_events = [e["event"] for e in session["events"]]
    assert step_events.count("wizard_step_completed") == 2
    assert step_events[-1] == "login_succeeded"

    # No shape returned by login_wizard() -- or the mutated session -- may
    # ever contain the plaintext secret.
    assert CANARY not in str(result)
    assert CANARY not in str(session)


@pytest.mark.asyncio
async def test_login_wizard_completes_three_step_login_with_totp_2fa(tmp_path):
    vault = _vault(tmp_path)
    password_handle = vault.secret_handle("password", domain="example.com", field_role="password")

    seed = _totp_seed()
    seed_copy = seed  # kept only for this test's own leak assertions below
    vault.set_secret("totp_seed", seed, domain="example.com")
    seed_handle = vault.secret_handle("totp_seed", domain="example.com", field_role="totp_seed")
    expected_code = HitlRouter().generate_totp(seed)
    # The orchestrator derives its own fresh code from the seed at the
    # moment it fills the 2FA field (see _totp_codes_near_now's docstring),
    # so the fake page must accept any code valid within a small window of
    # "now" -- exactly like a real TOTP backend -- rather than only the one
    # value frozen here, or this test flakes whenever the 30s step counter
    # ticks over between this line and the orchestrator's own derivation.
    valid_codes = _totp_codes_near_now(seed)
    del seed

    camouflage = _ContractCamouflage()
    orchestrator = LoginOrchestrator()
    page = _FakeWizardPage(require_2fa=True, valid_codes=valid_codes)

    steps = [
        {"name": "username", "fields": {"username": "demo"}, "advance": "next"},
        {"name": "password", "fields": {"password": password_handle}, "advance": "login"},
        {
            "name": "2fa",
            "fields": {"code": TotpField(seed_handle=seed_handle)},
            "advance": "verify",
            "optional": True,
        },
    ]

    session: dict = {}
    result = await orchestrator.login_wizard(
        session, page, "example.com", steps, camouflage, vault, "wizard-session-2"
    )

    assert result["success"] is True
    assert result["cookies_captured"] is True
    assert result["promoted_signer"] is not None

    # Neither the password nor the TOTP seed/derived code may ever surface.
    assert CANARY not in str(result)
    assert CANARY not in str(session)
    assert seed_copy not in str(result)
    assert seed_copy not in str(session)
    assert expected_code not in str(result)
    assert expected_code not in str(session)


@pytest.mark.asyncio
async def test_login_wizard_skips_absent_optional_2fa_step(tmp_path):
    """When the account doesn't require 2FA, the 2FA screen never appears --
    an ``optional`` step whose fields can't be located is skipped, not
    treated as a failure, and the flow still succeeds via the password
    step's own transition to "protected"."""
    vault = _vault(tmp_path)
    password_handle = vault.secret_handle("password", domain="example.com", field_role="password")

    seed = _totp_seed()
    vault.set_secret("totp_seed", seed, domain="example.com")
    seed_handle = vault.secret_handle("totp_seed", domain="example.com", field_role="totp_seed")
    del seed

    camouflage = _ContractCamouflage()
    orchestrator = LoginOrchestrator()
    page = _FakeWizardPage(require_2fa=False)

    steps = [
        {"name": "username", "fields": {"username": "demo"}, "advance": "next"},
        {"name": "password", "fields": {"password": password_handle}, "advance": "login"},
        {
            "name": "2fa",
            "fields": {"code": TotpField(seed_handle=seed_handle)},
            "advance": "verify",
            "optional": True,
        },
    ]

    session: dict = {}
    result = await orchestrator.login_wizard(
        session, page, "example.com", steps, camouflage, vault, "wizard-session-3"
    )

    assert result["success"] is True
    assert result["cookies_captured"] is True

    step_events = [e["event"] for e in session["events"]]
    assert "wizard_step_skipped" in step_events


@pytest.mark.asyncio
async def test_login_wizard_fails_without_raising_on_wrong_step_credential(tmp_path):
    """A wrong credential partway through the wizard must fail the flow
    (without raising, and without ever exposing the plaintext secret) --
    the fake page simply never advances off its current screen, so the
    following step's fields become unlocatable."""
    vault = _vault(tmp_path)
    handle = vault.secret_handle("password", domain="example.com", field_role="password")
    camouflage = _ContractCamouflage()
    orchestrator = LoginOrchestrator()
    # The page only accepts "demo" as the username; this attempt uses a
    # different one, so the fake page's username screen never advances.
    page = _FakeWizardPage(valid_username="demo")

    steps = [
        {"name": "username", "fields": {"username": "not-demo"}, "advance": "next"},
        {"name": "password", "fields": {"password": handle}, "advance": "login"},
    ]

    session: dict = {}
    result = await orchestrator.login_wizard(
        session, page, "example.com", steps, camouflage, vault, "wizard-session-4"
    )

    assert result["success"] is False
    assert result["cookies_captured"] is False
    assert result["promoted_signer"] is None
    assert result.get("failed_step") == "password"
    assert CANARY not in str(result)
    assert CANARY not in str(session)


@pytest.mark.asyncio
async def test_login_wizard_fails_without_raising_on_wrong_totp_code(tmp_path):
    """A wrong 2FA code must fail the flow -- without raising, and without
    ever leaking the TOTP seed or the (wrong) derived code."""
    vault = _vault(tmp_path)
    password_handle = vault.secret_handle("password", domain="example.com", field_role="password")

    seed = _totp_seed()
    vault.set_secret("totp_seed", seed, domain="example.com")
    seed_handle = vault.secret_handle("totp_seed", domain="example.com", field_role="totp_seed")
    del seed

    camouflage = _ContractCamouflage()
    orchestrator = LoginOrchestrator()
    # The page expects a fixed code that will never match a freshly derived
    # TOTP code.
    page = _FakeWizardPage(require_2fa=True, valid_code="000000")

    steps = [
        {"name": "username", "fields": {"username": "demo"}, "advance": "next"},
        {"name": "password", "fields": {"password": password_handle}, "advance": "login"},
        {
            "name": "2fa",
            "fields": {"code": TotpField(seed_handle=seed_handle)},
            "advance": "verify",
        },
    ]

    session: dict = {}
    result = await orchestrator.login_wizard(
        session, page, "example.com", steps, camouflage, vault, "wizard-session-5"
    )

    assert result["success"] is False
    assert result["cookies_captured"] is False
    assert result["promoted_signer"] is None
    assert result.get("failed_step") == "post_login_check"
    assert CANARY not in str(result)
    assert CANARY not in str(session)
