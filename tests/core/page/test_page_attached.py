"""Hydra's tab in the person's running browser: a real Chromium with a debugging port stands for it.

"The person" is a second Playwright connection to that same browser: their tabs,
their sign-in and their dialogs must be left alone, and Hydra's tab must send
nothing the gate did not allow.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World, WorldConfig
from page_testing import LOOPBACK, LocalSite, chromium_installed

from hydra_aci.core import api
from hydra_aci.core.page import ChromiumHost
from hydra_aci.core.page.host import _silence
from hydra_aci.core.ports import PauseReply
from hydra_aci.core.schema import PERSON, Caller, Decision, IdentityMode, PauseAnswer, RunStatus

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest.fixture(scope="module")
def their_browser(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A Chromium the person started themselves, with a debugging port; yields its address."""

    if not chromium_installed():
        pytest.skip("Chromium is not installed")
    from playwright.sync_api import sync_playwright

    found: list[str] = []
    with sync_playwright() as playwright:
        found.append(playwright.chromium.executable_path)
    profile = tmp_path_factory.mktemp("their-profile")
    process = subprocess.Popen(
        [found[0], "--headless=new", "--no-sandbox", "--no-first-run", "--remote-debugging-port=0",
         "--disable-crash-reporter", "--disable-crashpad-for-testing", "--window-size=1280,900",
         f"--user-data-dir={profile}", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    port_file = profile / "DevToolsActivePort"
    for _ in range(200):
        if port_file.is_file() and port_file.read_text().strip():
            break
        time.sleep(0.1)
    yield f"http://127.0.0.1:{port_file.read_text().split()[0]}"
    assert process.poll() is None, "Hydra must never close the person's browser"
    process.terminate()
    process.wait(timeout=20)


@pytest_asyncio.fixture(loop_scope="module")
async def person(their_browser: str) -> AsyncIterator[Any]:
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.connect_over_cdp(their_browser, no_defaults=True)
        yield browser.contexts[0]


ACCOUNT = """<!doctype html><h1>Account</h1><p id=who></p>
<form method=post action=/pay target=_blank><input name=amount value=5><button>Pay</button></form>
<script>document.getElementById('who').textContent =
  document.cookie.includes('session=ada') ? 'Signed in as Ada' : 'Sign in';</script>"""


def account(site: LocalSite) -> str:
    site.add("/login", "<h1>ok</h1>", headers=[("Set-Cookie", "session=ada; Path=/; Max-Age=600")])
    site.add("/pay", "<h1>paid</h1>")
    site.add("/away", "", status=302, headers=[("Location", "/cart?action=delete")])
    site.add("/cart", "<h1>cart</h1>")
    site.add("/worker.js", "fetch('/pay', {method: 'POST', body: 'worker'}).finally(() => postMessage(1))",
             content_type="text/javascript")
    return site.add("/account", ACCOUNT)


async def test_their_sign_in_serves_person_session_pages_only_and_their_tabs_stay(
        their_browser: str, person: Any, site: LocalSite) -> None:
    url = account(site)
    mine = await person.new_page()
    await mine.goto(site.base + "/login")
    await mine.goto(url)

    async with ChromiumHost(allow=LOOPBACK, person_browser=their_browser) as host:
        host.checks = {site.base: {"planted": "1"}}
        theirs = await host.open_page(identity=IdentityMode.PERSON_SESSION)
        await theirs.goto(url)
        agent = await host.open_page(identity=IdentityMode.AGENT)
        await agent.goto(url)
        assert "Signed in as Ada" in (await theirs.snapshot()).text
        assert "Signed in as Ada" not in (await agent.snapshot()).text
        agents = {hit.headers["user-agent"] for hit in site.hits if hit.path == "/account"}
        assert await theirs.pw.evaluate("navigator.userAgent") == await mine.evaluate("navigator.userAgent")
        assert await mine.evaluate("navigator.userAgent") in agents

        # Their own tab is not routed: their own POST goes through, and their dialog waits for them.
        asked: list[str] = []

        async def answer_later(dialog: Any) -> None:
            await asyncio.sleep(1.0)
            asked.append(dialog.message)
            await dialog.accept()

        mine.on("dialog", answer_later)
        await mine.evaluate("setTimeout(() => { window.said = confirm('mine') }, 0)")
        await asyncio.sleep(1.5)
        assert asked == ["mine"] and await mine.evaluate("window.said") is True
        await mine.evaluate("fetch('/pay', {method: 'POST', body: 'by the person'})")
        assert [hit.body for hit in site.posts("/pay")] == [b"by the person"]

    assert not mine.is_closed() and mine.url == url
    assert [p.url for p in person.pages if p.url.startswith(site.base)] == [url]  # Hydra's tab is gone
    assert {c["name"] for c in await person.cookies(site.base)} == {"session"}  # nothing was put into their profile
    await mine.close()


async def test_nothing_unapproved_leaves_hydras_tab_in_their_browser(
        their_browser: str, person: Any, site: LocalSite) -> None:
    url = account(site)
    site.add("/frame", "<script>fetch('/pay', {method: 'POST', body: 'frame'})</script>")
    before = len(person.pages)

    async with ChromiumHost(allow=LOOPBACK, person_browser=their_browser) as host:
        page = await host.open_page(identity=IdentityMode.PERSON_SESSION)
        await page.goto(site.base + "/login")  # the site's cookies still arrive through the added policy
        await page.goto(url)
        assert "Signed in as Ada" in (await page.snapshot()).text
        tab = page.pw
        await tab.evaluate("fetch('/pay', {method: 'POST', body: 'fetch'}).catch(() => 0)")
        await tab.evaluate("new Promise(done => { new Worker('/worker.js').onmessage = done; })")
        await tab.evaluate("navigator.sendBeacon('/pay', 'beacon')")
        await tab.evaluate("fetch('/pay', {method: 'POST', body: 'keepalive', keepalive: true}).catch(() => 0)")
        await tab.evaluate("const a = document.createElement('a'); a.href = '#pinged'; a.ping = '/pay';"
                           "document.body.append(a); a.click()")
        await tab.evaluate("new Promise(done => { new Worker(URL.createObjectURL(new Blob(["
                           "`fetch('${location.origin}/pay', {method: 'POST', body: 'blob'})"
                           ".finally(() => postMessage(1))`]))).onmessage = done; setTimeout(done, 2000) })")
        await tab.evaluate("fetch('/away').catch(() => 0)")  # a redirect into an action link
        await tab.evaluate("document.body.insertAdjacentHTML('beforeend', '<iframe src=/frame></iframe>')")
        assert await tab.evaluate("window.open('/cart?popup=1') === null")  # no window the gate cannot see
        assert await tab.evaluate("!!document.createElement('iframe') && typeof RTCPeerConnection") == "undefined"
        await tab.get_by_role("button", name="Pay").click()  # target=_blank: stays in this tab, and is held
        await tab.evaluate("addEventListener('pagehide', () => navigator.sendBeacon('/pay', 'leaving'))")
        await asyncio.sleep(1.0)
        assert len(person.pages) == before + 1 and page.capture.hold_count >= 4
        await page.close()
        await asyncio.sleep(0.5)

    assert site.posts() == []
    assert not [h for h in site.hits if "action=delete" in h.path or "popup" in h.path]
    assert [h.path for h in site.hits if h.path in ("/away", "/frame")] == ["/away", "/frame"]  # both were reached
    assert len(person.pages) == before


async def test_a_closing_page_sends_nothing_more(their_browser: str, person: Any, site: LocalSite) -> None:
    """Request interception can miss what a page sends as it goes; the tab itself is cut off first."""

    url = account(site)
    async with ChromiumHost(allow=LOOPBACK, person_browser=their_browser) as host:
        page = await host.open_page(identity=IdentityMode.PERSON_SESSION)
        await page.goto(url)
        await _silence(page.pw)
        await page.pw.evaluate("fetch('/late').catch(() => 0)")
        await asyncio.sleep(0.5)

    assert not [h for h in site.hits if h.path == "/late"]


async def test_a_private_address_the_person_did_not_name_is_refused_in_their_browser(
        their_browser: str, sites: list[LocalSite]) -> None:
    named, unnamed = sites[0], sites[1]
    if named.base.split(":")[1] == unnamed.base.split(":")[1]:
        pytest.skip("only one loopback address can be bound here")
    unnamed.hits.clear()
    async with ChromiumHost(allow=["127.0.0.1"], person_browser=their_browser) as host:
        page = await host.open_page(identity=IdentityMode.PERSON_SESSION)
        await page.goto(named.add("/outside", "<h1>outside</h1>"))
        assert "outside" in (await page.snapshot()).text
        await page.goto(unnamed.add("/inside", "<h1>inside</h1>"))
        assert "inside" not in (await page.snapshot()).text
    assert unnamed.hits == []


async def test_only_a_debugging_address_on_this_machine_is_taken() -> None:
    for address in ("http://example.com:9222", "https://127.0.0.1:9222", "file:///tmp/x"):
        with pytest.raises(ValueError):
            ChromiumHost(person_browser=address)


# --- end to end: the same write path, in their browser ---------------------------------


class Person:
    device = "test"

    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        self.versions: list[int] = []

    def attended(self) -> bool:
        return True

    async def present(self, record: Any) -> None:
        self.versions.append(record.version)

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        return PauseReply(PauseAnswer(decision=self.decision, version_seen=self.versions[-1], device=self.device,
                                      at="2026-01-01T00:00:00Z"))

    async def withdraw(self, pause_id: str) -> None:
        return None

    async def notify(self, message: str) -> None:
        return None


PLAN = (Path(__file__).parents[3] / "benchmarks" / "adapters" / "plans" / "js-sites.json")


def booking(server: WorldServer) -> tuple[World, str, str, str]:
    import json

    world = server.load(WorldConfig.from_dict({"variants": {"gym": []}}, seed=1))
    url = server.bases["gym"]
    goal = (f"Book me into the 07:30 spin class on Thursday 14 January 2027 at Flex Studio ({url}). "
            "My name is Nora Keller. Give me the booking reference.")
    return world, url, goal, json.loads(PLAN.read_text(encoding="utf-8"))["form-gym-spin"]


@pytest.mark.parametrize("decision", [Decision.APPROVE, Decision.DECLINE])
async def test_a_booking_in_their_browser_is_committed_once_and_only_when_approved(
        their_browser: str, person: Any, tmp_path: Path, decision: Decision) -> None:
    before = len(person.pages)
    approver = Person(decision)
    with WorldServer() as server:
        world, url, goal, plan = booking(server)
        async with api.Hydra(api.scripted_model(plan), store_path=tmp_path / "store.db", person=approver,
                             allow=api.named_private_destination(url), person_browser=their_browser) as hydra:
            hydra.egress._interval = {mode: 0.0 for mode in IdentityMode}
            result = await hydra.run(goal, url)
            identities = {p.identity for p in hydra.browser._tabs}  # type: ignore[union-attr]
    assert approver.versions, [c.detail for c in result.causes]
    if decision is Decision.APPROVE:
        assert result.status is RunStatus.VERIFIED, [c.detail for c in result.causes]
        assert [c.action for c in world.commits] == ["gym.book"]
    else:
        assert world.commits == []
    assert identities <= {IdentityMode.PERSON_SESSION}
    assert len(person.pages) == before


async def test_an_outside_callers_run_is_not_given_the_persons_sign_in(their_browser: str, tmp_path: Path) -> None:
    seen: list[IdentityMode | None] = []
    async with api.Hydra(api.scripted_model("done answer=\"x\""), store_path=tmp_path / "store.db",
                         person_browser=their_browser) as hydra:

        async def spy(goal: str, target: str | None, options: Any) -> None:
            seen.append(options.identity)

        hydra._spine.run = spy  # type: ignore[union-attr, assignment, method-assign]
        await hydra.run("read it")
        await hydra.run("read it", options=api.RunOptions(asked_by=Caller(caller="agent", caller_id="a1")))
        await hydra.run("read it", options=api.RunOptions(asked_by=PERSON))
    assert seen == [IdentityMode.PERSON_SESSION, None, IdentityMode.PERSON_SESSION]


async def test_the_option_is_refused_for_another_machine_and_needs_the_harness_core(
        capsys: pytest.CaptureFixture[str]) -> None:
    from hydra_aci.cli.core_run import run_core
    from hydra_aci.cli.parser import build_parser

    args = build_parser().parse_args(["run", "read", "http://example.com/", "--core",
                                      "--my-browser", "http://example.com:9222"])
    assert await run_core(args) == 2
    assert "on this machine" in capsys.readouterr().err


async def test_a_sign_in_in_their_browser_is_confirmed_on_the_approval_page() -> None:
    """No separate sign-in window: their sign-ins stay in their browser, and typing cannot confirm."""

    from types import SimpleNamespace

    from hydra_aci.core.schema import PauseReason
    from hydra_aci.core.surfaces.terminal import TerminalPerson

    person = TerminalPerson(own_browser=True)
    card = SimpleNamespace(reason=PauseReason.AUTHENTICATION, sign_in_url="http://shop.test/", asked_by=PERSON,
                           site="shop.test")
    shown: list[Any] = []

    async def approval(record: Any) -> None:
        shown.append(record)

    person._cards["p1"] = SimpleNamespace(card=card)  # type: ignore[assignment]
    person.attended = lambda: True  # type: ignore[method-assign]
    person._approval = approval  # type: ignore[assignment, method-assign]
    await person.wait("p1", timeout_s=1)
    person.close()
    assert len(shown) == 1
