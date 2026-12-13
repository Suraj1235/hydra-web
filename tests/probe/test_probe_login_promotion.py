"""Tests for the Task 9 Wave 2 login -> promoted-signer -> auth_required seam.

``hydra_aci.probe._maybe_login_and_promote_auth`` ties
``hydra_aci.auth.sessions.LoginOrchestrator`` into the Task 8
observe->promote->verify loop: once a configured login flow succeeds and its
cookies are promoted to a ``RequestSigner``, the promoted cookie is re-scoped
under the exact ``probe_auth::{domain}::{header}`` vault-key convention
``hydra_aci.probe._resolve_auth_handle`` already knows how to look up -- so a
later ``auth_required`` promotion candidate observed in the same probe loop
(an XHR carrying a ``Cookie`` header) can be satisfied by the freshly
promoted signer instead of staying permanently unbound.

Uses the same hermetic ``FakeLoginPage`` pattern as
``tests/test_auth_sessions.py`` (no real browser dependency) plus a real
``SecurityVault``/``BiometricCamouflage`` so the whole chain -- login fill,
cookie capture, signer promotion, vault-key bridging, and
``_resolve_auth_handle`` binding -- is exercised end to end.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from hydra_aci.heads.head5_camouflage import BiometricCamouflage
from hydra_aci.heads.head6_vault import SecretHandle, SecurityVault
from hydra_aci.probe import (
    ProbeObservation,
    _maybe_login_and_promote_auth,
    _resolve_auth_handle,
)

CANARY = "HYDRA_PROBE_LOGIN_PROMOTION_CANARY"
DOMAIN = "shop.example"


def _vault(tmp_path, password: str = CANARY) -> SecurityVault:
    vault = SecurityVault(storage_path=str(tmp_path / "vault.json"))
    vault.set_secret("password", password, domain=DOMAIN)
    return vault


class _ContractCamouflage(BiometricCamouflage):
    """Implements ``execute_injection`` per its documented contract, matching
    the real production behavior in ``head5_camouflage.py`` (resolve the
    handle, type it, discard it) -- see ``tests/test_auth_sessions.py`` for
    the identical pattern."""

    def __init__(self) -> None:
        super().__init__()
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
    """A hermetic login-page double, modeled on refapp's ``/login`` flow."""

    def __init__(
        self,
        *,
        valid_username: str = "demo",
        valid_password: str = CANARY,
    ):
        self.url = f"https://{DOMAIN}/login"
        self._valid_username = valid_username
        self._valid_password = valid_password
        self._submitted = False
        self.mouse = _FakeMouse(self)
        self.context = _FakeContext()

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
            and self.username_el.value == self._valid_username
            and self.password_el.value == self._valid_password
        ):
            return "<html>PROTECTED_OK</html>"
        return "<html>login failed</html>"

    async def _click_at(self, x: float, y: float) -> None:
        box = self.submit_el._box
        if box["x"] <= x <= box["x"] + box["width"] and box["y"] <= y <= box["y"] + box["height"]:
            await self._submit()

    async def _submit(self) -> None:
        self._submitted = True
        if (
            self.username_el.value == self._valid_username
            and self.password_el.value == self._valid_password
        ):
            self.url = f"https://{DOMAIN}/protected"
            self.context._cookies = [
                {"name": "session", "value": "tok-xyz789", "domain": DOMAIN, "path": "/"}
            ]


def _observation(**overrides) -> ProbeObservation:
    defaults = dict(
        method="GET",
        url=f"https://{DOMAIN}/api/orders",
        origin=f"https://{DOMAIN}",
        request_schema=None,
        response_schema={"type": "object", "properties": {}, "required": []},
        status_code=200,
        source_head="H3",
    )
    defaults.update(overrides)
    return ProbeObservation(**defaults)


def test_login_promotion_binds_a_later_auth_required_candidate(tmp_path):
    vault = _vault(tmp_path)
    handle = vault.secret_handle("password", domain=DOMAIN, field_role="password")
    camouflage = _ContractCamouflage()
    page = _FakeLoginPage()

    session: Dict[str, Any] = {
        "session_id": "sess-login-1",
        "vault": vault,
        "camouflage": camouflage,
        "login_credentials": {"username": "demo", "password": handle},
        "events": [],
    }

    # Before login, an auth_required candidate carrying a Cookie header has
    # no bound handle -- fail closed.
    observation = _observation()
    assert _resolve_auth_handle(session, observation, ["Cookie"]) is None

    _maybe_login_and_promote_auth(session, page, f"https://{DOMAIN}/login")

    assert session["login_result"]["success"] is True
    assert session["login_result"]["cookies_captured"] is True
    # The promoted signer object itself must never be serialized into the
    # redaction-safe result mirror this helper keeps on the session.
    assert "promoted_signer" not in session["login_result"]

    # After login, the same candidate now resolves to a bound auth handle.
    bound = _resolve_auth_handle(session, observation, ["Cookie"])
    assert bound is not None
    assert bound["header"] == "Cookie"
    assert bound["vault_key"] == f"probe_auth::{DOMAIN}::cookie"

    # And that vault key really is usable -- get_secret returns the promoted
    # cookie header, never the login password.
    resolved = vault.get_secret(bound["vault_key"], domain=DOMAIN)
    assert "session=tok-xyz789" in resolved
    assert CANARY not in resolved

    # The plaintext password must never leak into any redaction-safe shape.
    assert CANARY not in str(session)
    assert CANARY not in str(session["events"])


def test_login_promotion_is_attempted_at_most_once_per_session(tmp_path):
    vault = _vault(tmp_path)
    handle = vault.secret_handle("password", domain=DOMAIN, field_role="password")
    camouflage = _ContractCamouflage()
    page = _FakeLoginPage()

    session: Dict[str, Any] = {
        "session_id": "sess-login-2",
        "vault": vault,
        "camouflage": camouflage,
        "login_credentials": {"username": "demo", "password": handle},
        "events": [],
    }

    _maybe_login_and_promote_auth(session, page, f"https://{DOMAIN}/login")
    assert session["login_result"]["success"] is True

    # A second attempt (e.g. the next probe-loop iteration) must be a no-op:
    # the page is reset to logged-out state, but the recorded result must
    # not be overwritten with a fresh (and here, doomed-to-fail) attempt.
    page.url = f"https://{DOMAIN}/login"
    page.username_el.value = ""
    page.password_el.value = ""
    page._submitted = False

    _maybe_login_and_promote_auth(session, page, f"https://{DOMAIN}/login")
    assert session["login_result"]["success"] is True


def test_login_promotion_is_a_noop_without_login_credentials(tmp_path):
    vault = _vault(tmp_path)
    camouflage = _ContractCamouflage()
    page = _FakeLoginPage()

    session: Dict[str, Any] = {
        "session_id": "sess-login-3",
        "vault": vault,
        "camouflage": camouflage,
        "events": [],
    }

    _maybe_login_and_promote_auth(session, page, f"https://{DOMAIN}/login")

    assert "login_result" not in session
    observation = _observation()
    assert _resolve_auth_handle(session, observation, ["Cookie"]) is None


def test_login_promotion_reports_failure_without_raising_on_wrong_credentials(tmp_path):
    vault = _vault(tmp_path)
    handle = vault.secret_handle("password", domain=DOMAIN, field_role="password")
    camouflage = _ContractCamouflage()
    page = _FakeLoginPage(valid_password="not-the-canary")

    session: Dict[str, Any] = {
        "session_id": "sess-login-4",
        "vault": vault,
        "camouflage": camouflage,
        "login_credentials": {"username": "demo", "password": handle},
        "events": [],
    }

    _maybe_login_and_promote_auth(session, page, f"https://{DOMAIN}/login")

    assert session["login_result"]["success"] is False
    observation = _observation()
    assert _resolve_auth_handle(session, observation, ["Cookie"]) is None
    assert CANARY not in str(session)
