"""Settle: expectation first, a composite for weak steps, and honest page states (§14.2)."""

from __future__ import annotations

import time
from typing import Any

import pytest
from page_testing import LocalSite, find, wanted

from hydra_aci.core.page import close_overlay, is_private_choice
from hydra_aci.core.schema import Expectation, HumanStep, IdentityMode, PageState, Verb, Verdict

pytestmark = pytest.mark.asyncio(loop_scope="module")


async def click(page: Any, name: str) -> None:
    element = find(await page.snapshot(), name)
    report = await page.act(HumanStep(verb=Verb.CLICK, target=element.descriptor), element.handle)
    assert report.performed, report.detail


def results_page(script: str) -> str:
    return f"<!doctype html><button onclick=\"{script}\">Search</button><ul id=r></ul>"


DELAYED = {
    "timer": "setTimeout(()=>r.insertAdjacentHTML('beforeend','<li>Result A</li>'), 900)",
    "fetch": "fetch('/data').then(x=>x.text()).then(t=>r.insertAdjacentHTML('beforeend','<li>Result A</li>'))",
    "chunks": "let i=0; const f=()=>{ r.insertAdjacentHTML('beforeend','<li>Row '+i+'</li>'); if(++i<8) setTimeout(f,100); else r.insertAdjacentHTML('beforeend','<li>Result A</li>')}; f()",
    "message": "const c=new MessageChannel(); c.port1.onmessage=()=>setTimeout(()=>r.insertAdjacentHTML('beforeend','<li>Result A</li>'),600); c.port2.postMessage(1)",
}


@pytest.mark.parametrize("how", sorted(DELAYED))
async def test_weak_steps_wait_for_the_step_effects(page: Any, site: LocalSite, how: str) -> None:
    """EXE-7/8: requests the step caused, causal timers and streaming rows are waited for."""

    site.add("/data", "ok", content_type="text/plain", delay=0.8)
    await page.goto(site.add(f"/weak-{how}", results_page(DELAYED[how])))
    await click(page, "Search")
    report = await page.settle()
    assert "Result A" in await page.read_text(), (how, report)
    assert report.state is PageState.LOADED


async def test_an_expectation_returns_as_soon_as_it_holds(page: Any, site: LocalSite) -> None:
    """BUILD 4: the step's exact expectation decides first; no passive wait after it holds."""

    html = results_page("r.insertAdjacentHTML('beforeend','<li>Instant</li>'); setInterval(()=>document.title=String(Math.random()),50)")
    await page.goto(site.add("/expect", html))
    await click(page, "Search")
    started = time.perf_counter()
    report = await page.settle(expect=Expectation(region_text=("list", "Instant")))
    assert report.state is PageState.LOADED and time.perf_counter() - started < 1.0


async def test_an_expectation_true_before_the_act_waits_for_quiet(page: Any, site: LocalSite) -> None:
    """A check that already held before the act cannot show the act worked, so the page must go quiet."""

    html = """<!doctype html><h1>Results</h1><p id=n>old</p>
    <button onclick="setTimeout(()=>n.textContent='new', 700)">Refresh</button>"""
    await page.goto(site.add("/stale", html))
    await click(page, "Refresh")
    await page.settle(expect=Expectation(element=wanted("heading", "Results")))
    assert "new" in await page.read_text()


async def test_long_polls_and_tickers_do_not_block(page: Any, site: LocalSite) -> None:
    """Report 10 §2.2: a long poll or a clock must not make every step wait out its budget."""

    site.add("/poll", "ok", content_type="text/plain", delay=20)
    html = """<!doctype html><p id=clock>0</p><button>Idle</button><script>
    fetch('/poll'); setInterval(()=>{clock.textContent = Date.now()}, 100)</script>"""
    await page.goto(site.add("/ticker", html))
    await click(page, "Idle")
    started = time.perf_counter()
    report = await page.settle()
    assert time.perf_counter() - started < 2.5, report
    assert report.state is PageState.LOADED


async def test_a_page_that_never_settles_is_reported_not_passed(page: Any, site: LocalSite) -> None:
    """EXE-11/12: a page still changing at the budget's end says so."""

    html = """<!doctype html><ul id=r></ul><button onclick="setInterval(()=>r.insertAdjacentHTML('beforeend','<li>x</li>'), 60)">Stream</button>"""
    await page.goto(site.add("/forever", html))
    await click(page, "Stream")
    report = await page.settle(timeout_s=1.0)
    assert report.state in (PageState.CHANGING, PageState.LOADING) and not report.state.settled
    result = await page.check(Expectation(text="rows appeared"))
    assert result.verdict is Verdict.UNSURE


BANNER = """<!doctype html><main><button>Buy</button></main>
<div id=cookie-consent style="position:fixed;bottom:0;left:0;right:0;height:50%;background:#eee">
<p>We use cookies for marketing.</p>
<button onclick="document.title='accepted'; this.parentNode.remove()">Accept all</button>
<button onclick="document.title='essential'; this.parentNode.remove()">Only essential cookies</button></div>"""


async def test_consent_gets_the_most_private_choice_never_accept(page: Any, site: LocalSite) -> None:
    """EXE-10: a consent banner is answered privately; "Accept all" is never clicked."""

    await page.goto(site.add("/banner", BANNER))
    assert await page.frames.evaluate(page.frames.get(""), "document.title") == "essential"
    assert page.consent_choices[-1] == "Only essential cookies"
    for label in ("Accept all", "Accept", "Allow all", "OK", "Agree and continue", "Reject all but accept analytics"):
        assert not is_private_choice(label), label
    for label in ("Reject all", "Necessary only", "Accept only essential cookies", "Tout refuser", "Alle ablehnen",
                  "Continue without accepting", "Decline optional cookies"):
        assert is_private_choice(label), label


async def test_a_banner_without_a_private_choice_is_left_and_reported_as_overlay(page: Any, site: LocalSite) -> None:
    html = BANNER.replace("Only essential cookies", "Manage preferences")
    report = await page.goto(site.add("/banner-accept", html))
    assert report.state is PageState.OVERLAY
    assert await page.frames.evaluate(page.frames.get(""), "document.title") != "accepted"


async def test_other_overlays_close_by_their_close_control_twice_at_most(page: Any, site: LocalSite) -> None:
    """EXE-108: obstruction recovery closes by the close control, never by subscribing."""

    html = """<!doctype html><button>Buy</button><div role=dialog aria-modal=true style="position:fixed;inset:0;background:#fff">
    <p>Subscribe for offers</p><button onclick="document.title='subscribed'">Subscribe</button>
    <button onclick="this.parentNode.remove()">No thanks</button></div>"""
    report = await page.goto(site.add("/newsletter", html))
    assert report.state is PageState.OVERLAY
    assert await close_overlay(page) == "No thanks"
    assert await close_overlay(page) is None
    assert await page.frames.evaluate(page.frames.get(""), "document.title") != "subscribed"


async def test_walls_sign_in_and_errors_are_classified(page: Any, site: LocalSite) -> None:
    """EXE-96: a challenge or refusal is not content; sign-in pages are reported."""

    site.add("/challenge", "<!doctype html><title>Just a moment...</title><h1>Checking your browser before accessing</h1>", status=503)
    site.add("/forbidden", "<!doctype html><h1>403 Forbidden</h1>", status=403)
    site.add("/broken", "<!doctype html><h1>Oops</h1>", status=500)
    site.add("/login", "<!doctype html><title>Sign in</title><label>Password <input type=password></label>")
    expected = {"/challenge": PageState.WALL, "/forbidden": PageState.WALL, "/broken": PageState.ERROR,
                "/login": PageState.LOGIN}
    for path, state in expected.items():
        report = await page.goto(site.base + path)
        assert report.state is state, (path, report)
    read = await page.act(HumanStep(verb=Verb.READ), None)
    assert read.performed  # a sign-in page is readable
    await page.goto(site.base + "/forbidden")
    assert not (await page.act(HumanStep(verb=Verb.READ), None)).performed


async def test_goto_refuses_non_web_urls(page: Any) -> None:
    for url in ("file:///etc/hosts", "data:text/html,hi", "chrome://version"):
        with pytest.raises(ValueError):
            await page.goto(url)


async def test_narrow_and_wide_layouts_are_told_apart(host: Any, site: LocalSite) -> None:
    """SCH-15: layout is form factor plus the serving host and its landmarks."""

    html = """<!doctype html><meta name=viewport content="width=device-width"><nav class=desk>Menu</nav><main>x</main>
    <style>@media (max-width: 599px) { .desk { display: none } }</style>"""
    url = site.add("/layout", html)
    layouts = {}
    for factor in ("narrow", "medium", "wide"):
        from hydra_aci.core.schema import FormFactor

        page = await host.open_page(identity=IdentityMode.AGENT, form_factor=FormFactor(factor))
        try:
            await page.goto(url)
            layouts[factor] = await page.layout()
        finally:
            await page.close()
    assert [layouts[f].form_factor.value for f in ("narrow", "medium", "wide")] == ["narrow", "medium", "wide"]
    assert layouts["narrow"].variant.landmarks == ("main",)
    assert layouts["medium"].same_page_as(layouts["wide"]) and not layouts["narrow"].same_page_as(layouts["wide"])


async def test_a_decline_in_a_non_cookie_dialog_is_not_clicked(page: Any, site: LocalSite) -> None:
    """Only cookie and tracking banners are answered; other choices belong to the person."""

    html = """<!doctype html><div role=dialog aria-modal=true style="position:fixed;inset:0;background:#fff">
    <p>Updated privacy terms: accept to keep your account.</p>
    <button onclick="document.title='declined'">Decline</button><button>Accept</button></div>"""
    report = await page.goto(site.add("/terms", html))
    assert report.state is PageState.OVERLAY
    assert await page.frames.evaluate(page.frames.get(""), "document.title") != "declined"
