"""Z5: `_login_succeeded` says "logged in" when nothing says so.

`LoginOrchestrator._login_succeeded` (auth/sessions.py) claims a session on two
things: the URL no longer contains the substring ``login``, or the body contains
the literal ``PROTECTED_OK``. Whatever it claims is promoted -- `login()` then
captures the browser's cookies and mints a domain-locked `RequestSigner` from
them (auth/sessions.py:212-219), which later makes direct, unattended API calls.
So a wrong answer here does not stop at a wrong boolean: it manufactures a
credential out of an anonymous session and hands it to the rest of Hydra.

MEASURED live over plain HTTP, no browser, no credentials of any kind::

    https://appleid.apple.com/sign-in        200 -> predicate says LOGGED IN
    https://signin.aws.amazon.com/signin     400 -> predicate says LOGGED IN
    https://slack.com/signin                 403 -> predicate says LOGGED IN
    https://httpbin.org/status/401           401 -> predicate says LOGGED IN

Those are not error pages reached after a failed submit. Two of them are the
UNTOUCHED SIGN-IN PAGE of a mainstream site -- the predicate returns True on its
first poll iteration, before the click's navigation could possibly have landed,
because the site spells it "sign-in" instead of "login". The audit's
`/account/error` case is real too, and covered below, but this is the wider hole.

The refusal text used here is the REAL banner measured from
``POST https://the-internet.herokuapp.com/authenticate`` with deliberately wrong
credentials -- 303 -> /login, and, with the flash cookie kept, the page gains
exactly ``your username is invalid! &times; login`` (the site names whichever
field it checked first; "Your password is invalid!" is the same banner for a
right username). The accepted text is the same site's real success page,
already recorded at ``tests/runtime/test_a_rejected_submit_is_not_a_success.py:64``.

Fed through the fixed predicate, that real before/after pair verdicts False both
when the page stayed put and when it navigated to an innocent-looking
``/account/dashboard``; the shipped predicate answered True for both.

THE OTHER HALF MATTERS MORE. A predicate that got stricter and started refusing
GENUINE logins would be a worse regression than the bug, so the three shapes a
real success actually takes are pinned here and must pass before AND after:
a login that navigates, a login that 302s to a protected page, and a login that
never changes the URL at all (`about:blank` + a DOM mutation, which is exactly
what `tests/test_a_two_page_login_is_reachable.py` drives in a real browser --
and there the password box is STILL VISIBLE after the successful login).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from hydra_aci.auth import LoginOrchestrator

# ----------------------------------------------------------------------
# Real measured page bodies. No credential material is stored here.
# ----------------------------------------------------------------------

SIGN_IN_PAGE = (
    "<html><body><h1>Sign in</h1><form>"
    '<input name="username" type="text">'
    '<input name="password" type="password">'
    '<button id="login">Sign in</button>'
    "</form></body></html>"
)

#: The real banner the-internet.herokuapp.com serves for a refused login,
#: measured with the flash cookie kept (see this module's docstring).
REFUSED_PAGE = (
    '<html><body><div class="flash error">Your username is invalid! &times;</div>'
    "<h1>Sign in</h1><form>"
    '<input name="username" type="text">'
    '<input name="password" type="password">'
    '<button id="login">Sign in</button>'
    "</form></body></html>"
)

#: The real page the same site serves for an accepted login.
ACCEPTED_PAGE = (
    '<html><body><div class="flash success">You logged into a secure area! x</div>'
    "<h1>Secure Area</h1><p>Welcome to the Secure Area. When you are done click "
    "logout below.</p><a href='/logout'>Logout</a></body></html>"
)

#: What benchmarks/refapp/server.py:564 serves at /protected after its 302.
REFAPP_PROTECTED_PAGE = "<html><body><h1>PROTECTED_OK</h1></body></html>"

#: What httpbin.org/status/401 and benchmarks/refapp serve for a refusal.
UNAUTHORIZED_PAGE = (
    "<html><body><h1>401 Unauthorized</h1><p>Invalid credentials.</p></body></html>"
)


# ----------------------------------------------------------------------
# Doubles: the smallest page/H5/H6 surface `login()` actually touches.
# ----------------------------------------------------------------------


class _Element:
    def __init__(self, name: str) -> None:
        self.name = name
        self.value = ""


class _ScriptedPage:
    """A login page whose submit produces a scripted outcome.

    Models exactly what a real page shows the orchestrator: a ``url`` that may
    or may not move, and a ``content()`` that may or may not change. Nothing
    else about the outcome is observable at this seam, which is the point.
    """

    def __init__(
        self,
        *,
        url: str,
        after_url: Optional[str] = None,
        html: str = SIGN_IN_PAGE,
        after_html: Optional[str] = None,
        cookies: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.url = url
        self._after_url = after_url
        self._html = html
        self._after_html = after_html if after_html is not None else html
        self.submitted = False
        self.cookies = list(cookies or [])
        self._elements = {
            "username": _Element("username"),
            "password": _Element("password"),
            "login": _Element("login"),
        }

    async def query_selector(self, selector: str) -> Optional[_Element]:
        lowered = (selector or "").lower()
        for name in ("password", "username", "login"):
            if name in lowered:
                return self._elements[name]
        return None

    async def content(self) -> str:
        return self._after_html if self.submitted else self._html

    def submit(self) -> None:
        self.submitted = True
        if self._after_url is not None:
            self.url = self._after_url


class _Camouflage:
    """Head 5 stand-in: locate, type, click. Records nothing secret."""

    def __init__(self) -> None:
        self.clicked: List[str] = []

    async def adaptive_locate(self, page: Any, field_role: str, _kind: str) -> Any:
        return await page.query_selector(field_role)

    async def human_type(self, element: Any, value: str, is_secret: bool = False) -> None:
        element.value = value

    async def execute_injection(self, page: Any, descriptor: Any, vault: Any) -> None:
        element = await page.query_selector(descriptor.field_role)
        if element is None:
            raise Exception("field not located")
        element.value = "<injected>"

    async def human_move_and_click(self, page: Any, target_name: str, role: str = "button") -> None:
        element = await page.query_selector(target_name)
        if element is None:
            raise Exception(f"no control named {target_name}")
        self.clicked.append(target_name)
        page.submit()


class _Signer:
    def __init__(self, cookie_header: str) -> None:
        self.cookie_header = cookie_header


class _Vault:
    """Head 6 stand-in that records the promotion, so a promotion that should
    never have happened is visible instead of merely implied."""

    def __init__(self, page: _ScriptedPage) -> None:
        self._page = page
        self.promoted: List[str] = []

    async def isolate_cookies(self, _page: Any, _session_id: str) -> List[Dict[str, Any]]:
        return list(self._page.cookies)

    def set_secret(self, key: str, value: str, **_kwargs: Any) -> None:
        self.promoted.append(value)

    def use_credentials(self, _scope: Dict[str, Any], fn: Any) -> Any:
        return fn(_Signer(self.promoted[-1] if self.promoted else ""))


async def _login(page: _ScriptedPage, *, domain: str = "example.com") -> Dict[str, Any]:
    session: Dict[str, Any] = {}
    vault = _Vault(page)
    result = await LoginOrchestrator().login(
        session,
        page,
        domain,
        {"username": "someone", "password": "not-a-real-password"},
        _Camouflage(),
        vault,
        "sid-1",
    )
    result["_events"] = session.get("events", [])
    result["_promoted"] = vault.promoted
    return result


@pytest.fixture(autouse=True)
def _fast_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the (correct, deliberate) post-submit wait from costing 5s a test.

    The bound itself is the fix for a different defect and is not under test
    here; only what the check CONCLUDES is.
    """
    monkeypatch.setattr(LoginOrchestrator, "_POST_LOGIN_SETTLE_SECONDS", 0.2)
    monkeypatch.setattr(LoginOrchestrator, "_POST_LOGIN_POLL_SECONDS", 0.02)


# ----------------------------------------------------------------------
# THE DEFECT: a refusal is reported as a session, and promoted.
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_sign_in_page_that_never_moved_is_not_a_session() -> None:
    """MEASURED: https://appleid.apple.com/sign-in, 200, untouched.

    The page did not navigate and did not change a single character. There is
    no evidence of anything, and "no evidence" must not read as "logged in".
    """
    page = _ScriptedPage(url="https://appleid.apple.com/sign-in")

    result = await _login(page, domain="appleid.apple.com")

    assert result["success"] is False, (
        "an unsubmitted sign-in page was reported as a logged-in session"
    )


@pytest.mark.asyncio
async def test_a_401_is_not_a_session() -> None:
    """MEASURED: https://httpbin.org/status/401, 401 Unauthorized.

    The strongest "you are NOT authenticated" answer the web has.
    """
    page = _ScriptedPage(
        url="https://httpbin.org/status/401",
        after_html=UNAUTHORIZED_PAGE,
    )

    result = await _login(page, domain="httpbin.org")

    assert result["success"] is False, "a 401 Unauthorized was reported as a session"


@pytest.mark.asyncio
async def test_the_refusal_banner_is_read_even_when_the_url_says_nothing() -> None:
    """The real herokuapp refusal, served at a URL with no 'login' in it.

    The page's own words are the evidence. The URL is not.
    """
    page = _ScriptedPage(
        url="https://example.com/signin",
        after_html=REFUSED_PAGE,
    )

    result = await _login(page)

    assert result["success"] is False, (
        "the page said 'Your username is invalid!' and it was called a session"
    )


@pytest.mark.asyncio
async def test_a_refusal_that_redirects_to_an_error_page_is_not_a_session() -> None:
    """The audit's case verbatim: the failed login lands on /account/error."""
    page = _ScriptedPage(
        url="https://example.com/signin",
        after_url="https://example.com/account/error",
        after_html=REFUSED_PAGE,
    )

    result = await _login(page)

    assert result["success"] is False, "/account/error was reported as a session"


@pytest.mark.asyncio
async def test_a_refused_login_promotes_no_signer() -> None:
    """WHY THE BOOLEAN MATTERS. Real sites hand an anonymous visitor a session
    cookie whether or not the login worked. On a false success those cookies
    are promoted into a domain-locked RequestSigner and used for unattended
    direct API calls -- a credential manufactured out of a refusal.
    """
    page = _ScriptedPage(
        url="https://example.com/signin",
        after_url="https://example.com/account/error",
        after_html=REFUSED_PAGE,
        cookies=[{"name": "visitor", "value": "anon-1", "domain": "example.com"}],
    )

    result = await _login(page)

    assert result["success"] is False
    assert result["promoted_signer"] is None, "a refused login minted a RequestSigner"
    assert result["cookies_captured"] is False
    assert result["_promoted"] == [], "anonymous cookies were promoted into the vault"


@pytest.mark.asyncio
async def test_a_page_that_went_dark_is_not_a_session() -> None:
    """A tab whose context is closing answers nothing at all. "The text changed
    (to nothing)" is not a login -- unreadable is unreadable."""
    page = _ScriptedPage(url="https://example.com/signin", after_url="", after_html="")

    result = await _login(page)

    assert result["success"] is False, "a dead page was reported as a session"


@pytest.mark.asyncio
async def test_the_fixture_marker_alone_is_not_a_session() -> None:
    """`PROTECTED_OK` is a fixture string, not a contract with the web.

    Its only producer anywhere is this repo's benchmarks/refapp/server.py:564.
    A page that never moved is not a session just because those 12 bytes appear
    somewhere in its body.
    """
    page = _ScriptedPage(
        url="https://example.com/login",
        html=REFAPP_PROTECTED_PAGE,
        after_html=REFAPP_PROTECTED_PAGE,
    )

    result = await _login(page)

    assert result["success"] is False, "a fixture marker on an unmoved page was a session"


# ----------------------------------------------------------------------
# THE BOUND: a genuine login must still be recognised. These pass BEFORE
# the fix and must pass AFTER it -- a stricter predicate that starts
# refusing real logins is a worse regression than the bug.
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_genuine_login_that_navigates_is_still_a_session() -> None:
    """The real accepted page from the-internet.herokuapp.com: /login -> /secure."""
    page = _ScriptedPage(
        url="https://the-internet.herokuapp.com/login",
        after_url="https://the-internet.herokuapp.com/secure",
        after_html=ACCEPTED_PAGE,
        cookies=[{"name": "rack.session", "value": "tok-1", "domain": "the-internet.herokuapp.com"}],
    )

    result = await _login(page, domain="the-internet.herokuapp.com")

    assert result["success"] is True
    assert result["cookies_captured"] is True
    assert result["promoted_signer"] is not None


@pytest.mark.asyncio
async def test_the_refapp_login_shape_is_still_a_session() -> None:
    """benchmarks/refapp/server.py:611 -- 302 /login -> /protected + Set-Cookie."""
    page = _ScriptedPage(
        url="http://127.0.0.1:8099/login",
        after_url="http://127.0.0.1:8099/protected",
        after_html=REFAPP_PROTECTED_PAGE,
        cookies=[{"name": "refapp_session", "value": "tok-2", "domain": "127.0.0.1"}],
    )

    result = await _login(page, domain="127.0.0.1")

    assert result["success"] is True
    assert result["promoted_signer"] is not None


@pytest.mark.asyncio
async def test_a_dashboard_that_merely_says_failed_is_still_a_session() -> None:
    """The word "failed" on a page you NAVIGATED to is furniture, not a verdict.

    A CI dashboard is the first thing a great many real logins land on. Refusing
    a genuine session because its landing page lists a failed build would be a
    worse regression than the bug this file closes -- so the single-word
    evidence is admissible only when the submit did not move the page at all.
    """
    page = _ScriptedPage(
        url="https://ci.example.com/signin",
        after_url="https://ci.example.com/dashboard",
        after_html=(
            "<html><body><h1>Dashboard</h1><ul><li>build #41 failed</li>"
            "<li>build #42 error</li></ul><button>Try again</button></body></html>"
        ),
        cookies=[{"name": "sid", "value": "tok-4", "domain": "ci.example.com"}],
    )

    result = await _login(page, domain="ci.example.com")

    assert result["success"] is True, "a genuine login was thrown away over the word 'failed'"


@pytest.mark.asyncio
async def test_a_landing_url_is_read_by_whole_words_not_substrings() -> None:
    """`/invalidate-cache` is not "invalid", and `?next=/login` has still left
    the sign-in screen. A stricter predicate must get stricter about EVIDENCE,
    not about string luck."""
    page = _ScriptedPage(
        url="https://example.com/signin",
        after_url="https://example.com/admin/invalidate-cache?next=/login",
        after_html="<html><body><h1>Cache</h1><p>Signed in as someone.</p></body></html>",
        cookies=[{"name": "sid", "value": "tok-5", "domain": "example.com"}],
    )

    result = await _login(page)

    assert result["success"] is True


@pytest.mark.asyncio
async def test_a_genuine_login_that_never_changes_the_url_is_still_a_session() -> None:
    """The shape `tests/test_a_two_page_login_is_reachable.py` drives in a REAL
    browser: `set_content` leaves the URL at ``about:blank`` forever, the login
    is proved only by the DOM changing -- and the password box is still visible
    afterwards, so "a password field is present" can never mean "not logged in".
    """
    page = _ScriptedPage(
        url="about:blank",
        html=SIGN_IN_PAGE,
        after_html=(
            "<html><body><h1>Sign in</h1><form>"
            '<input name="username" type="text">'
            '<input name="password" type="password">'
            '<button id="login">Sign in</button>'
            "</form><div id='out'>Welcome to the Secure Area</div></body></html>"
        ),
        cookies=[{"name": "sid", "value": "tok-3", "domain": "example.com"}],
    )

    result = await _login(page)

    assert result["success"] is True, "a genuine login with no URL change was refused"
    assert result["promoted_signer"] is not None
