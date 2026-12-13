"""FORM-14: `login_wizard` drives a multi-page login perfectly and nothing
could ever call it.

`LoginOrchestrator` IS live in production -- `mcp_engine.py:195` builds one and
`:1791` calls `.login()`. Only `login_wizard` (auth/sessions.py:207) was
orphaned: a repo-wide grep found it named by its own docstring, its own five
tests, and nothing else. So a stranger could not reach a username-then-password
flow without writing custom Python that imports `LoginOrchestrator` directly --
which is not a capability, it is a library.

MEASURED, on a two-page form with the same fake H5 the other auth tests use:

    login() -> {'success': False, ...}
    events  -> [{'event': 'login_failed', 'reason': 'no_matching_fields'}]
    page    -> still showing 'Sign in | Username | Next'

The fix is a retry inside `login()` itself rather than at the MCP call site:
`login()` is the ONE production entry point, so every caller -- present and
future -- gets the multi-page flow instead of one call site getting it and the
next orphan being created next to it.

THE TRIGGER MUST NOT MISFIRE. It is gated on BOTH halves: the single-page
attempt failed with a typed reason, AND the page shape says "a username-like
field is here and a password field is not" -- which is what step 1 of a
multi-page login looks like and what nothing else looks like.
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from hydra_aci.auth import LoginOrchestrator

TWO_PAGE_FORM = """
<html><body>
<h1>Sign in</h1>
<form id="s1" onsubmit="return false">
  <input id="username" name="username" type="text">
  <button id="next" onclick="show2()">Next</button>
</form>
<form id="s2" style="display:none" onsubmit="return false">
  <input id="password" name="password" type="password">
  <button id="login" onclick="done()">Login</button>
</form>
<div id="out"></div>
<script>
function show2(){
  if(!document.getElementById('username').value){return;}
  document.getElementById('s1').style.display='none';
  document.getElementById('s2').style.display='';
}
function done(){
  document.getElementById('out').innerText =
    document.getElementById('password').value === 'SuperSecretPassword!'
      ? 'Welcome to the Secure Area' : 'Your password is invalid!';
}
</script>
</body></html>
"""

ONE_PAGE_FORM = """
<html><body>
<form onsubmit="return false">
  <input id="username" name="username" type="text">
  <input id="password" name="password" type="password">
  <button id="login" onclick="document.getElementById('out').innerText=
      'Welcome to the Secure Area'">Login</button>
</form>
<div id="out"></div>
</body></html>
"""

NOT_A_LOGIN = """
<html><body><h1>Search</h1>
<input id="q" name="q" type="text"><button id="go">Go</button></body></html>
"""


class FakeCamouflage:
    """Minimal Head 5 stand-in: locate by field role, type, click by name."""

    def __init__(self) -> None:
        self.clicked: list[str] = []

    async def adaptive_locate(self, page, field_role, _kind):
        for sel in (f"#{field_role}", f"[name='{field_role}']", f"input[type='{field_role}']"):
            element = await page.query_selector(sel)
            if element is not None and await element.is_visible():
                return element
        return None

    async def human_type(self, element, value, is_secret=False):
        await element.fill(value)

    async def execute_injection(self, page, descriptor, vault):
        element = await self.adaptive_locate(page, descriptor.field_role, "input")
        if element is None:
            raise Exception("field not located")
        await element.fill(vault.reveal(descriptor.handle_id))

    async def human_move_and_click(self, page, target_name, role="button"):
        element = await page.query_selector(f"#{target_name}")
        if element is None:
            element = await page.query_selector(f"button:has-text('{target_name}')")
        if element is None or not await element.is_visible():
            raise Exception(f"no control named {target_name}")
        self.clicked.append(target_name)
        await element.click()


class FakeVault:
    async def isolate_cookies(self, _page, _session_id):
        return None


@pytest_asyncio.fixture
async def page():
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        chrome_page = await browser.new_page()
        yield chrome_page
        await browser.close()


async def _login(chrome_page, html):
    await chrome_page.set_content(html)
    session: dict = {"events": []}
    camouflage = FakeCamouflage()
    result = await LoginOrchestrator().login(
        session,
        chrome_page,
        "example.test",
        {"username": "tomsmith", "password": "SuperSecretPassword!"},
        camouflage,
        FakeVault(),
        "sid",
    )
    return result, session, camouflage


@pytest.mark.asyncio
async def test_a_username_then_password_login_completes(page) -> None:
    """THE DEFECT. Today this returns success=False/no_matching_fields and the
    page never leaves step 1."""
    result, session, camouflage = await _login(page, TWO_PAGE_FORM)

    assert "Welcome to the Secure Area" in await page.inner_text("body")
    assert result["success"] is True
    assert camouflage.clicked == ["next", "login"]
    events = [e["event"] for e in session["events"]]
    assert "login_succeeded" in events


@pytest.mark.asyncio
async def test_the_single_page_login_is_untouched(page) -> None:
    """The shipped path must not pay for the new one: a normal login never
    reaches the wizard and never clicks a second control."""
    result, session, camouflage = await _login(page, ONE_PAGE_FORM)

    assert result["success"] is True
    assert camouflage.clicked == ["login"], "the wizard fired on a one-page form"
    assert [e["event"] for e in session["events"]] == ["login_succeeded"]


@pytest.mark.asyncio
async def test_a_page_that_is_not_a_login_does_not_trigger_the_wizard(page) -> None:
    """The trigger's other half. A search box is a text input too, and firing a
    login wizard at one would type a username into somebody's search field."""
    result, session, camouflage = await _login(page, NOT_A_LOGIN)

    assert result["success"] is False
    assert camouflage.clicked == []
    assert any(e["event"] == "login_failed" for e in session["events"])


@pytest.mark.asyncio
async def test_the_login_reports_the_typed_reason_it_failed_for(page) -> None:
    """The retry decision needs the reason, and so does anyone debugging a
    failed login -- it was only ever written into the session event log."""
    _result, session, _camouflage = await _login(page, NOT_A_LOGIN)

    reasons = [e.get("reason") for e in session["events"] if e["event"] == "login_failed"]
    assert "no_matching_fields" in reasons


def test_login_wizard_now_has_a_production_caller() -> None:
    """The point of the exercise. A capability nothing can invoke is not a
    capability -- this repo has shipped five of those."""
    import inspect

    from hydra_aci.auth import sessions

    orchestrator = sessions.LoginOrchestrator
    # The reachability CHAIN, statically: production `login()` -> the retry ->
    # `login_wizard`. The behavioural proof is the two-page test above; this
    # one fails loudly if a refactor quietly cuts the link and re-orphans it.
    assert "_multi_page_login_steps" in inspect.getsource(orchestrator.login)
    assert "self.login_wizard(" in inspect.getsource(orchestrator.login)
