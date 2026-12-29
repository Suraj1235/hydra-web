"""Capture and the request gate (§12.2.1, §16.7, BUILD decision 9)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from page_testing import AllowAll, LocalSite, find

from hydra_aci.core.page import network
from hydra_aci.core.ports import ExpectedRequest
from hydra_aci.core.schema import HumanStep, IdentityMode, Verb
from hydra_aci.core.testing import ScriptedGate

asyncio_module = pytest.mark.asyncio(loop_scope="module")


def test_credentials_never_enter_a_captured_record() -> None:
    """SCH-05: auth headers removed, credential body fields and CSRF tokens redacted."""

    headers = network.redact_headers({"Authorization": "Bearer abc123456789012345", "Cookie": "sid=1",
                                      "X-CSRF-Token": "tok", "X-API-Key": "k", "Accept": "text/html"})
    assert headers == {"x-csrf-token": "[REDACTED]", "accept": "text/html"}
    body = network.redact_body(b"username=nora&password=Lindenweg-24%21&csrf=abc", "application/x-www-form-urlencoded")
    assert b"Lindenweg" not in body and b"nora" in body and b"abc" not in body  # type: ignore[operator]
    data = json.loads(network.redact_body(b'{"user":"n","password":"p4ss","card_number":"4111111111111111"}',
                                          "application/json") or b"")
    assert data == {"user": "n", "password": "[REDACTED]", "card_number": "[REDACTED]"}
    assert network.redact_body(b'{"q": "mug"}', "application/json") == b'{"q": "mug"}'


@pytest.mark.parametrize(("body", "kind"), [
    (b'<meta name="csrf-token" content="s3cretMeta"><input type="hidden" name="authenticity_token" value="s3cretForm">'
     b'<input type=password name=pw value=s3cretTyped><div data-access-token="s3cretData">Trail bottle 12 CHF</div>'
     b'<script>window.apiKey = "s3cretScript"; var cfg = {"refresh_token":"s3cretJson"};</script>', "text/html"),
    ("<p>Trail bottle 12 CHF</p><input type=password value='s3cretTyped'> Zürich".encode("latin-1"),
     "text/html; charset=iso-8859-1"),
    (b"Trail bottle 12 CHF\nsession_token: s3cretLine\npassword=s3cretPair\nAuthorization: Bearer abcdefgh12345678abcd",
     "text/plain"),
    (b'{"item":"Trail bottle 12 CHF","access_token":"s3cretJson"}', "text/plain"),
], ids=["html", "latin-1 html", "text", "json sent as text"])
def test_html_and_text_bodies_lose_their_credentials(body: bytes, kind: str) -> None:
    """SCH-05: what is captured holds no credential, whatever its type."""

    clean = network.redact_body(body, kind) or b""

    assert b"s3cret" not in clean and b"abcdefgh12345678" not in clean, clean
    assert b"Trail bottle 12 CHF" in clean


def test_a_page_without_credentials_is_kept_byte_for_byte() -> None:
    page = '<label for="password">Password</label><input type="password" name="pw"><p>Zürich, secret garden</p>'.encode()

    assert network.redact_body(page, "text/html") == page


def test_the_gate_fails_closed() -> None:
    from hydra_aci.core.ports import OutgoingRequest

    class Broken:
        def check(self, request: Any) -> Any:
            raise RuntimeError("boom")

    assert not network.check_gate(Broken(), OutgoingRequest("GET", "https://x"))[0]  # type: ignore[arg-type]
    assert network.check_gate(None, OutgoingRequest("GET", "https://x"))[0]
    for method in ("POST", "PUT", "PATCH", "DELETE", "PROPFIND"):
        assert not network.check_gate(None, OutgoingRequest(method, "https://x"))[0]


API = """<!doctype html><button onclick="load()">Load</button><p id=out></p>
<script>async function load(){ const r = await fetch('/api/items?q=mug', {headers:{Authorization:'Bearer abcdefgh12345678abcdefgh'}});
out.textContent = (await r.json()).items.length; fetch('/api/unread'); navigator.sendBeacon('/beacon', 'x'); }</script>"""


@asyncio_module
async def test_bodies_are_captured_at_once_with_the_step_that_caused_them(page: Any, site: LocalSite) -> None:
    """EXE-26: the request an act caused and the server's answer, unread bodies included."""

    site.add("/api/items", '{"items": [1, 2], "access_token": "s3cr3t-value"}', content_type="application/json",
             headers=[("Set-Cookie", "sid=abc")])
    site.add("/api/unread", '{"never": "read"}', content_type="application/json")
    await page.goto(site.add("/api", API))
    load = find(await page.snapshot(), "Load")
    report = await page.act(HumanStep(verb=Verb.CLICK, target=load.descriptor), load.handle)
    assert report.performed
    await page.settle()
    await asyncio.sleep(0.2)
    requests = {r.url.split("/", 3)[3].split("?")[0]: r for r in await page.captured_requests()}
    items = requests["api/items"]
    assert items.status == 200 and items.initiator_step and items.initiator_step.startswith("click:")
    assert "authorization" not in items.request_headers and "set-cookie" not in items.response_headers
    assert b'"items": [1, 2]' in (items.response_body or b"") and b"s3cr3t" not in (items.response_body or b"")
    assert requests["api/unread"].response_body == b'{"never": "read"}'
    since = await page.captured_requests(since=items.id)
    assert items.id not in [r.id for r in since] and since


@asyncio_module
async def test_captured_html_and_text_bodies_are_redacted(page: Any, site: LocalSite) -> None:
    """SCH-05: the document and a text reply the page fetched, as the runtime keeps them."""

    site.add("/notes.txt", "session_token: s3cretNotes\n", content_type="text/plain; charset=utf-8")
    url = site.add("/account", '<!doctype html><meta name="csrf-token" content="s3cretMeta">'
                   '<input type="password" value="s3cretTyped"><p>Balance 12 CHF</p><script>fetch("/notes.txt")</script>')
    await page.goto(url)
    await page.settle()
    await page.capture.drain()

    bodies = b"".join(r.response_body or b"" for r in await page.captured_requests())

    assert b"Balance 12 CHF" in bodies and b"session_token" in bodies and b"s3cret" not in bodies, bodies


FORM = """<!doctype html><form method=post action=/order><input type=hidden name=item value=mug>
<input type=hidden name=qty value=1><button>Buy</button></form>"""


@asyncio_module
async def test_without_a_gate_no_write_leaves_the_page_and_the_form_stays(host: Any, site: LocalSite) -> None:
    """A page with no gate is read-only: the order is held and nothing reaches the server."""

    site.add("/order", "<p>ordered", content_type="text/html")
    url = site.add("/shop", FORM)
    page = await host.open_page(identity=IdentityMode.AGENT)
    try:
        await page.goto(url)
        buy = find(await page.snapshot(), "Buy")
        report = await page.act(HumanStep(verb=Verb.CLICK, target=buy.descriptor), buy.handle)
        await page.settle()
        held = [r for r in await page.captured_requests() if r.held]
        assert report.performed and [r.method for r in held] == ["POST"] and not site.posts("/order")
        assert await page.url() == url  # the filled form is still there
    finally:
        await page.close()


@asyncio_module
async def test_only_the_approved_request_leaves(host: Any, site: LocalSite) -> None:
    """BUILD 9: a state-changing request leaves only if it matches the approved intent."""

    site.add("/order", "<p>ordered")
    url = site.add("/shop", FORM)
    gate = ScriptedGate()
    page = await host.open_page(identity=IdentityMode.AGENT, gate=gate)
    try:
        await page.goto(url)
        gate.expect("intent_1", [ExpectedRequest(method="POST", url_pattern="/order")])
        buy = find(await page.snapshot(), "Buy")
        await page.act(HumanStep(verb=Verb.CLICK, target=buy.descriptor), buy.handle)
        await page.settle()
        assert [h.body for h in site.posts("/order")] == [b"item=mug&qty=1"]
        gate.clear("intent_1")
        await page.goto(url)
        buy = find(await page.snapshot(), "Buy")
        await page.act(HumanStep(verb=Verb.CLICK, target=buy.descriptor), buy.handle)
        await page.settle()
        assert len(site.posts("/order")) == 1 and gate.held
    finally:
        await page.close()


@asyncio_module
async def test_a_307_redirect_cannot_replay_a_write_past_the_gate(host: Any, sites: list[LocalSite]) -> None:
    """The browser re-sends a 307/308 body without routing it: the hop is checked too.

    net/'s guard follows a same-origin redirect of an approved write, never one to
    another origin or into an action URL.
    """

    site, other, _ = sites
    site.hits.clear()
    other.add("/elsewhere", "leaked")
    site.add("/first", "", status=307, headers=[("Location", other.base + "/elsewhere")])
    site.add("/other", "", status=307, headers=[("Location", "/account/delete")])
    site.add("/account/delete", "gone")
    url = site.add("/redirect", """<!doctype html><form method=post action=/first><input name=a value=1><button>Send</button></form>
    <button id=x onclick="fetch('/first', {method:'POST', body:'b=2'}).catch(()=>{})">Ajax</button>
    <button onclick="fetch('/other', {method:'POST', body:'c=3'}).catch(()=>{})">Delete hop</button>""")
    gate = ScriptedGate()
    gate.expect("i", [ExpectedRequest(method="POST", url_pattern="/first")])
    gate.expect("j", [ExpectedRequest(method="POST", url_pattern="/other")])
    page = await host.open_page(identity=IdentityMode.AGENT, gate=gate)
    try:
        await page.goto(url)
        for name in ("Ajax", "Send", "Delete hop"):
            button = find(await page.snapshot(), name)
            await page.act(HumanStep(verb=Verb.CLICK, target=button.descriptor), button.handle)
            await page.settle()
        assert len(site.posts("/first")) == 2 and len(site.posts("/other")) == 1
        assert not other.posts("/elsewhere") and not site.posts("/account/delete")
        held = [r.url for r in await page.captured_requests() if r.held]
        assert [u.rsplit("/", 1)[-1] for u in held] == ["elsewhere", "elsewhere", "delete"], held
        assert await page.url() == url  # a held form redirect keeps the page and its values
    finally:
        await page.close()


@asyncio_module
async def test_websocket_messages_pass_only_through_the_gate(host: Any, site: LocalSite) -> None:
    """A WebSocket write is a write: held without a gate, sent with one."""

    from websockets.asyncio.server import serve

    received: list[str] = []

    async def echo(socket: Any) -> None:
        async for message in socket:
            received.append(message)
            await socket.send(f"echo {message}")

    async with serve(echo, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        url = site.add("/ws", f"""<!doctype html><p id=out>waiting</p><script>
        const s = new WebSocket('ws://127.0.0.1:{port}/'); s.onopen = () => s.send('transfer 100');
        s.onmessage = (e) => out.textContent = e.data;</script>""")
        for gate, delivered in ((None, []), (AllowAll(), ["transfer 100"])):
            received.clear()
            page = await host.open_page(identity=IdentityMode.AGENT, gate=gate)
            try:
                await page.goto(url)
                await asyncio.sleep(0.5)
                assert received == delivered, gate
                frames = [r for r in await page.captured_requests() if r.resource_type == "websocket"]
                assert frames and frames[0].held is (gate is None)
                if gate is not None:
                    assert "echo transfer 100" in await page.read_text()
            finally:
                await page.close()


@asyncio_module
async def test_embedded_state_and_screenshot(page: Any, site: LocalSite) -> None:
    """§12.2.1: server-rendered JSON and framework state are read with the capture."""

    html = """<!doctype html><script type="application/ld+json">{"@type":"Product","name":"Mug","offers":{"price":"12.00"}}</script>
    <script id=__NEXT_DATA__ type="application/json">{"props":{"sku":"m-1"}}</script><meta property="og:title" content="Mug">
    <script>window.__INITIAL_STATE__ = {cart: {count: 2}};</script><p>Mug</p>"""
    await page.goto(site.add("/product", html))
    state = await page.embedded_state()
    assert state["ld_json"][0]["offers"]["price"] == "12.00"
    assert state["json_scripts"]["__NEXT_DATA__"]["props"]["sku"] == "m-1"
    assert state["meta"]["og:title"] == "Mug" and state["globals"]["__INITIAL_STATE__"]["cart"]["count"] == 2
    shot = await page.screenshot(region=(0, 0, 2000, 500))
    width = int.from_bytes(shot[16:20], "big")
    assert shot[:8] == b"\x89PNG\r\n\x1a\n" and width <= 1024
    with pytest.raises(ValueError):
        await page.screenshot(region=(0, 0, 0, 10))


@asyncio_module
async def test_worker_and_popup_redirect_hops_are_checked_and_canonical_ones_pass(
        host: Any, sites: list[LocalSite]) -> None:
    """Redirect hops of workers and popups never reach a page session: the guard is browser-wide."""

    site, other, _ = sites
    site.hits.clear()
    for path in ("/worker", "/popup"):
        other.add(path + "-elsewhere", "leaked")
        site.add(path, "", status=307, headers=[("Location", other.base + path + "-elsewhere")])
    site.add("/cart", "", status=308, headers=[("Location", "/cart/")])
    site.add("/cart/", "added")
    url = site.add("/hops", """<!doctype html><form method=post action=/popup target=_blank><button>Popup</button></form>
      <form method=post action=/cart><button>Cart</button></form>
      <script>window.work = () => new Promise((done) => { const w = new Worker(URL.createObjectURL(new Blob([
        "fetch('" + location.origin + "/worker', {method: 'POST', body: 'w'}).then(() => postMessage(1), () => postMessage(2))"])));
        w.onmessage = (e) => done(e.data); });</script>""")
    gate = ScriptedGate()
    for path in ("/worker", "/popup", "/cart"):
        gate.expect(path, [ExpectedRequest(method="POST", url_pattern=path)])
    page = await host.open_page(identity=IdentityMode.AGENT, gate=gate)
    try:
        await page.goto(url)
        assert await page.pw.evaluate("work()") == 2
        popup = find(await page.snapshot(), "Popup")
        await page.act(HumanStep(verb=Verb.CLICK, target=popup.descriptor), popup.handle)
        await asyncio.sleep(0.5)
        await page.return_to_opener()
        cart = find(await page.snapshot(), "Cart")
        await page.act(HumanStep(verb=Verb.CLICK, target=cart.descriptor), cart.handle)
        await page.settle()
        assert site.posts("/worker") and site.posts("/popup")
        assert not other.posts("/worker-elsewhere") and not other.posts("/popup-elsewhere")
        assert site.posts("/cart/")  # a trailing-slash redirect is the same destination
    finally:
        await page.close()
