"""Hostile pages: overridden built-ins, DOM clobbering, hung scripts (report 10 §2.4)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from page_testing import LocalSite, find

from hydra_aci.core.page import PageUnresponsive
from hydra_aci.core.schema import HumanStep, ParamRef, Verb

pytestmark = pytest.mark.asyncio(loop_scope="module")

HOSTILE = """<!doctype html><title>Hostile</title>
<form name="body" id=f><input name="addEventListener"><input name="childNodes"><input name="getAttribute">
<input name="querySelectorAll"><input name="localName"><input name="elements"><input name="parentElement">
<label>Email <input name="email"></label><button type=button onclick="document.querySelector('#out').textContent='sent'">Send it</button></form>
<img name="documentElement"><img name="readyState"><img name="querySelectorAll">
<div id=out></div>
<script>
  Array.prototype.map = () => []; Array.prototype.filter = () => []; JSON.stringify = () => '"forged"';
  Document.prototype.querySelectorAll = () => []; Element.prototype.querySelectorAll = () => [];
  Element.prototype.getAttribute = () => 'Forged name'; Element.prototype.getBoundingClientRect = () => ({x:0,y:0,width:0,height:0});
  window.MutationObserver = class { observe() {} }; window.CustomEvent = function () { throw new Error('no'); };
  Object.defineProperty(HTMLInputElement.prototype, 'value', { get: () => 'forged', set: () => {} });
</script>"""


async def test_overridden_built_ins_and_clobbering_do_not_change_reads(page: Any, site: LocalSite) -> None:
    """EXE-3: reads run in an isolated world with DOM access page markup cannot override."""

    await page.goto(site.add("/hostile", HOSTILE))
    snapshot = await page.snapshot()
    email = find(snapshot, "Email", "textbox")
    send = find(snapshot, "Send it", "button")
    typed = await page.act(HumanStep(verb=Verb.TYPE, target=email.descriptor, value=ParamRef(name="e")),
                           email.handle, value="a@example.test")
    assert typed.performed, typed.detail
    assert await page.read_value(email.handle) == "a@example.test"
    clicked = await page.act(HumanStep(verb=Verb.CLICK, target=send.descriptor), send.handle)
    assert clicked.performed and "sent" in await page.read_text()


async def test_a_hung_click_handler_is_stopped_and_reported(page: Any, site: LocalSite) -> None:
    """Every read has a deadline: a page stuck in its own script cannot hang the harness."""

    await page.goto(site.add("/hang", "<!doctype html><button onclick='while (true) {}'>Hang</button><p>after</p>"))
    button = find(await page.snapshot(), "Hang")
    started = time.perf_counter()
    report = await page.act(HumanStep(verb=Verb.CLICK, target=button.descriptor), button.handle)
    assert time.perf_counter() - started < 30
    assert not report.performed and "stopped" in report.detail
    assert "after" in await page.read_text()


async def test_a_busy_loop_started_by_the_page_does_not_hang_reads(page: Any, site: LocalSite) -> None:
    html = "<!doctype html><p>loop</p><script>setTimeout(() => { while (true) {} }, 100)</script>"
    await page.goto(site.add("/loop", html))
    await asyncio.sleep(0.3)
    try:
        text = await asyncio.wait_for(page.read_text(), 30)
    except PageUnresponsive:
        return
    assert "loop" in text


async def test_dialogs_never_block_and_confirmations_are_refused(page: Any, site: LocalSite) -> None:
    """A confirm() asks the person: it is dismissed and the act reports it did not happen."""

    html = """<!doctype html><button onclick="if (confirm('Delete everything?')) document.title='deleted'; alert('hi')">Delete</button>"""
    await page.goto(site.add("/confirm", html))
    button = find(await page.snapshot(), "Delete")
    report = await page.act(HumanStep(verb=Verb.CLICK, target=button.descriptor), button.handle)
    assert not report.performed and "dismissed" in report.detail
    assert await page.frames.evaluate(page.frames.get(""), "document.title") != "deleted"
    page.allow_dialog = True  # the approved commit
    report = await page.act(HumanStep(verb=Verb.CLICK, target=button.descriptor), button.handle)
    assert report.performed and await page.frames.evaluate(page.frames.get(""), "document.title") == "deleted"
