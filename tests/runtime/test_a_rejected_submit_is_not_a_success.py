"""A login the page REJECTED and one it ACCEPTED returned the same envelope.

MEASURED live through the production entry point
(`ActionExecutor.execute`, action ``submit_form``) against
https://the-internet.herokuapp.com/login, wrong password then right one:

    === REJECTED-login ===
      final url : https://the-internet.herokuapp.com/login
      page says : 'Your password is invalid!'
      ENVELOPE  : {"details": "Filled 2 field(s) and submitted the form.",
                   "post_action_evidence": {"settle": {"changed": false,
                   "polls": 21, "settled": false, "waited_s": 15.01}},
                   "success": true}

    === ACCEPTED-login ===
      final url : https://the-internet.herokuapp.com/secure
      page says : 'You logged into a secure area!'
      ENVELOPE  : {"details": "Filled 2 field(s) and submitted the form.", ...
                   "url_changed": true, ...  "success": true}

The rejected login reports ``success: true`` with the SAME details string and
NO change evidence at all. The page is shouting "Your password is invalid!" and
the envelope carries none of it. On a site that does not change URL on success
(any inline-error / SPA login) the two envelopes are byte-identical.

ROOT CAUSE: ``submit_form`` -- the one mutating action that most needs it -- is
absent from ``_VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS``, so:

  * no before/after visible-text snapshot is taken, and nothing compares the
    post-submit page;
  * ``_settle_after_server_work`` gets ``before_text=None``, so its baseline is
    None, ``changed`` can never become True and EVERY submit burns the entire
    15s settle deadline (measured above: 21 polls, 15.01s, on both runs);
  * a submit that moved nothing at all is indistinguishable from one that
    worked.

Second defect of the same class, found while fixing it: the visible-text attach
is NESTED inside the URL-set branch, so ``drag`` -- which IS in the visible-text
set -- can never have its evidence attached, because ``drag`` is not in
``_URL_CHANGE_EVIDENCE_ACTIONS``. The snapshot is taken and thrown away.

Silent wrongness is the worst outcome available: nobody is watching, and a
confident "submitted" over a refused login is worse than a crash.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydra_aci.action_executor import (
    _URL_CHANGE_EVIDENCE_ACTIONS,
    _VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS,
    ActionExecutor,
)

LOGIN_PAGE = (
    "Login Page This is where you can log into the secure area. Enter "
    "tomsmith for the username and SuperSecretPassword! for the password. "
    "Username Password Login Powered by Elemental Selenium"
)
REJECTED_PAGE = "Your password is invalid! x " + LOGIN_PAGE
ACCEPTED_PAGE = (
    "You logged into a secure area! x Secure Area Welcome to the Secure Area. "
    "When you are done click logout below. Logout Powered by Elemental Selenium"
)

SUBMIT_META = {
    "action": "submit_form",
    "name": "submit_form_login",
    "form_fields": [
        {"param": "username", "target": "Username", "role": "textbox"},
        {"param": "password", "target": "Password", "role": "textbox"},
    ],
}


class _Page:
    """A page whose visible text (and optionally url) the submit changes."""

    def __init__(self, text: str, url: str = "https://site.test/login") -> None:
        self.text = text
        self.url = url

    async def evaluate(self, _script, *_a, **_kw):
        return self.text

    async def wait_for_timeout(self, _ms):
        return None


@pytest.fixture()
def executor(monkeypatch):
    monkeypatch.setattr(ActionExecutor, "_SETTLE_DEADLINE_SECONDS", 0.4)
    monkeypatch.setattr(ActionExecutor, "_SETTLE_INTERVAL_SECONDS", 0.0)
    return ActionExecutor(SimpleNamespace())


def _stub_submit(monkeypatch, page: _Page, *, text: str, url=None, submitted=True):
    """Stand in for the real `_submit_form`: it fills, clicks, and the SITE
    responds. Everything under test lives in `execute`'s evidence seam."""

    async def _submit(_self, _page, _meta, _args, _session):
        page.text = text
        if url is not None:
            page.url = url
        result = {
            "success": True,
            "details": "Filled 2 field(s) and submitted the form.",
        }
        if submitted:
            result["submitted"] = True
        return result

    monkeypatch.setattr(ActionExecutor, "_submit_form", _submit)


async def _run(executor, page, session="s1"):
    return await executor.execute(page, dict(SUBMIT_META), {
        "username": "tomsmith", "password": "hunter2",
    }, session)


def _comparable(envelope):
    """The envelope minus the settle wait's own timing counters -- a poll count
    that happens to differ is not a way to tell a refused login from an accepted
    one."""
    stripped = dict(envelope)
    evidence = stripped.get("post_action_evidence")
    if isinstance(evidence, dict):
        evidence = dict(evidence)
        evidence.pop("settle", None)
        stripped["post_action_evidence"] = evidence
    return stripped


def test_submit_form_takes_a_visible_text_snapshot() -> None:
    """The one mutating action that most needs before/after evidence."""
    assert "submit_form" in _VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS, (
        "a submit's post-submit page is never compared with its pre-submit one"
    )


@pytest.mark.asyncio
async def test_a_rejected_submit_and_an_accepted_one_differ(executor, monkeypatch):
    """THE DEFECT, on a login that does NOT change url -- the two envelopes were
    byte-identical, so nothing downstream could tell them apart."""
    rejected_page = _Page(LOGIN_PAGE)
    _stub_submit(monkeypatch, rejected_page, text=REJECTED_PAGE)
    rejected = await _run(executor, rejected_page)

    accepted_page = _Page(LOGIN_PAGE)
    _stub_submit(monkeypatch, accepted_page, text=ACCEPTED_PAGE)
    accepted = await _run(executor, accepted_page, session="s2")

    assert _comparable(rejected) != _comparable(accepted), (
        "a refused login is reported exactly like an accepted one"
    )
    rendered_rejected = repr(rejected).lower()
    rendered_accepted = repr(accepted).lower()
    assert "invalid" in rendered_rejected, (
        "the page said 'Your password is invalid!' and the envelope does not"
    )
    assert "secure area" in rendered_accepted


@pytest.mark.asyncio
async def test_a_submit_that_changed_nothing_does_not_report_success(
    executor, monkeypatch
):
    """No url change, no text change: the submit produced NOTHING observable and
    must say so, not claim it worked."""
    page = _Page(LOGIN_PAGE)
    _stub_submit(monkeypatch, page, text=LOGIN_PAGE)
    result = await _run(executor, page)

    assert result.get("success") is not True, (
        "a submit with no observable effect was reported as a success"
    )
    assert result.get("error"), "a failed submit must carry an error the loop can act on"
    evidence = result.get("post_action_evidence") or {}
    assert evidence.get("submit_changed_page") is False


@pytest.mark.asyncio
async def test_a_submit_that_navigated_is_still_a_success(executor, monkeypatch):
    """The widened check must not fail a submit that plainly worked."""
    page = _Page(LOGIN_PAGE)
    _stub_submit(
        monkeypatch, page, text=ACCEPTED_PAGE, url="https://site.test/secure"
    )
    result = await _run(executor, page)

    assert result["success"] is True
    evidence = result["post_action_evidence"]
    assert evidence["url_changed"] is True
    assert evidence["visible_text_changed"] is True
    assert evidence["submit_changed_page"] is True


@pytest.mark.asyncio
async def test_a_fill_only_submit_is_not_judged_on_page_change(executor, monkeypatch):
    """`_submit_form` deliberately fills WITHOUT clicking when a form has several
    submit buttons. Typed values are not innerText, so that success must not be
    flipped by the no-change rule."""
    page = _Page(LOGIN_PAGE)
    _stub_submit(monkeypatch, page, text=LOGIN_PAGE, submitted=False)
    result = await _run(executor, page)

    assert result["success"] is True
    assert "submit_changed_page" not in (result.get("post_action_evidence") or {})


@pytest.mark.asyncio
async def test_the_settle_wait_for_a_submit_has_a_real_baseline(executor, monkeypatch):
    """`before_text=None` made the settle loop unable to ever see a change, so
    every submit polled to the full deadline (measured live: 21 polls, 15.01s)
    and reported `changed: false` over a page that had visibly changed."""
    page = _Page(LOGIN_PAGE)
    _stub_submit(monkeypatch, page, text=REJECTED_PAGE)
    result = await _run(executor, page)

    settle = (result.get("post_action_evidence") or {}).get("settle") or {}
    assert settle.get("changed") is True, (
        "the settle wait had no baseline, so a changed page reads as unchanged"
    )
    assert settle.get("settled") is True


@pytest.mark.asyncio
async def test_a_drag_gets_its_visible_text_evidence(executor, monkeypatch):
    """SAME CLASS: the visible-text attach was nested inside the url-set branch,
    and `drag` is not in the url set -- so its snapshot was taken and discarded."""
    assert "drag" in _VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS
    assert "drag" not in _URL_CHANGE_EVIDENCE_ACTIONS

    page = _Page(LOGIN_PAGE)

    async def _drag(_self, _page, _meta, _args):
        page.text = "Dropped! " + LOGIN_PAGE
        return {"success": True, "details": "dragged"}

    monkeypatch.setattr(ActionExecutor, "_drag", _drag)
    # `drag` is H5-enforced, so it needs the pointer primitive present.
    camouflage = SimpleNamespace(human_drag=lambda *a, **kw: None)
    result = await executor.execute(
        page,
        {"action": "drag", "name": "drag_box", "_camouflage": camouflage},
        {},
        "s-drag",
    )
    assert result["success"] is True, result

    evidence = result.get("post_action_evidence") or {}
    assert evidence.get("visible_text_changed") is True, (
        "a drag that changed the page produced no evidence of it"
    )
