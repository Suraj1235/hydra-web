"""The browser behind net/'s proxy and gate, and the channels that bypass them (§16.2, BUILD 9)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from page_testing import LOOPBACK, AllowAll, LocalSite, chromium_installed, find

from hydra_aci.core.ports import ExpectedRequest
from hydra_aci.core.schema import HumanStep, IdentityMode, PageState, Verb
from hydra_aci.core.testing import ScriptedGate

asyncio_module = pytest.mark.asyncio(loop_scope="module")
needs_chromium = pytest.mark.skipif(not chromium_installed(), reason="Chromium is not installed")


@pytest_asyncio.fixture(loop_scope="module")
async def sockets() -> AsyncIterator[tuple[int, list[str]]]:
    """A WebSocket server that records what reaches it."""

    from websockets.asyncio.server import serve

    received: list[str] = []

    async def echo(socket: Any) -> None:
        async for message in socket:
            received.append(message if isinstance(message, str) else message.decode())
            await socket.send(f"echo {received[-1]}")

    async with serve(echo, "127.0.0.1", 0) as server:
        yield server.sockets[0].getsockname()[1], received


@needs_chromium
@asyncio_module
async def test_private_addresses_are_refused_unless_the_person_opened_them(site: LocalSite) -> None:
    """§16.2: the default host reaches no private address; an allow-list entry opens exactly one."""

    from hydra_aci.core.page import ChromiumHost

    url = site.add("/private", "<!doctype html><p>internal")
    async with ChromiumHost() as closed:
        page = await closed.open_page(identity=IdentityMode.AGENT)
        report = await page.goto(url)
        assert report.state is PageState.ERROR and not site.hits
        assert closed.proxy is not None and closed.proxy.refusals
    async with ChromiumHost(allow=[url.split("/")[2]]) as opened:
        page = await opened.open_page(identity=IdentityMode.AGENT)
        assert (await page.goto(url)).state is PageState.LOADED and site.hits


@needs_chromium
def test_one_string_is_not_an_allow_list() -> None:
    from hydra_aci.core.page import ChromiumHost

    with pytest.raises(TypeError):
        ChromiumHost(allow="127.0.0.1")


@asyncio_module
async def test_action_links_are_held_for_a_read_only_page(page: Any, host: Any, site: LocalSite) -> None:
    """§12.1.4: a GET that names an action is a write; opening it needs an approved intent."""

    site.add("/start", "<!doctype html><a href='/logout'>Sign out</a>")
    site.add("/logout", "<p>bye")
    reader = await host.open_page(identity=IdentityMode.AGENT)
    try:
        await reader.goto(site.base + "/start")
        link = find(await reader.snapshot(), "Sign out")
        report = await reader.act(HumanStep(verb=Verb.CLICK, target=link.descriptor), link.handle)
        assert report.performed and "held by the request gate" in report.detail, report.detail
        assert not any(h.path == "/logout" for h in site.hits)
        assert (await reader.url()).endswith("/start")  # the page stays, not an error page
        assert (await reader.goto(site.base + "/logout")).state is PageState.ERROR
    finally:
        await reader.close()


FORM = """<!doctype html><form method=post action=/pay><input name=amount value=10><button>Pay</button></form>"""


@asyncio_module
async def test_a_held_form_post_says_so_and_keeps_the_page(host: Any, site: LocalSite) -> None:
    """An act whose write was held does not look done: the report names the held request."""

    url = site.add("/payform", FORM)
    page = await host.open_page(identity=IdentityMode.AGENT)
    try:
        await page.goto(url)
        pay = find(await page.snapshot(), "Pay")
        report = await page.act(HumanStep(verb=Verb.CLICK, target=pay.descriptor), pay.handle)
        await page.settle()
        assert "held by the request gate: POST" in report.detail and not site.posts("/pay")
        assert await page.url() == url and "Pay" in (await page.snapshot()).text
    finally:
        await page.close()


@asyncio_module
async def test_two_gates_never_share_a_browser(host: Any, site: LocalSite) -> None:
    """net/: redirect hops are not tied to a context, so each writing gate gets its own browser."""

    gate, other_gate = ScriptedGate(), ScriptedGate()
    pages = [await host.open_page(identity=IdentityMode.PERSON_SESSION, site="bank", gate=g)
             for g in (gate, other_gate, None)]
    try:
        browsers = {p.pw.context.browser for p in pages}
        assert len(browsers) == 3
        cookie = site.add("/set", "<p>ok", headers=[("Set-Cookie", "sid=1; Path=/")])
        await pages[0].goto(cookie)
        later = await host.open_page(identity=IdentityMode.PERSON_SESSION, site="bank", gate=ScriptedGate())
        pages.append(later)  # a new gate continues the live session of the same profile
        await later.goto(site.add("/who", "<p>who"))
        assert await later.pw.evaluate("document.cookie") == "sid=1"
    finally:
        for page in pages:
            await page.close()
    assert all(not b.is_connected() for b in browsers if b is not None) or len(browsers) == 1


@needs_chromium
@asyncio_module
async def test_the_agent_identity_signs_its_browser_requests(site: LocalSite) -> None:
    """§16.2 SAF-18: agent pages carry the signature; the person's pages do not."""

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from hydra_aci.core.net import AgentIdentity
    from hydra_aci.core.page import ChromiumHost

    url = site.add("/signed", "<!doctype html><p>x")
    signer = AgentIdentity(Ed25519PrivateKey.generate(), directory_url="https://id.example/keys")
    async with ChromiumHost(allow=LOOPBACK, signer=signer) as host:
        for identity in (IdentityMode.AGENT, IdentityMode.PERSON_SESSION):
            page = await host.open_page(identity=identity)
            await page.goto(url)
    agent, person = [h for h in site.hits if h.path == "/signed"]
    assert "signature" in agent.headers and "signature" not in person.headers


WORKER_SENDS = """const s = new WebSocket('ws://127.0.0.1:%d/');
s.onopen = () => { s.send('%s'); s.send(new TextEncoder().encode('%s-bytes')); };
s.onmessage = (e) => postMessage(e.data);"""


@asyncio_module
@pytest.mark.parametrize("kind", ["blob", "data", "network", "module", "nested"])
async def test_worker_websocket_sends_pass_only_through_the_gate(
        host: Any, site: LocalSite, sockets: tuple[int, list[str]], kind: str) -> None:
    """A worker's socket bypasses page routing: each send asks the gate and is dropped without it."""

    port, received = sockets
    code = WORKER_SENDS % (port, kind, kind)
    site.add(f"/w-{kind}.js", code, content_type="text/javascript")
    nested = f"const w = new Worker(URL.createObjectURL(new Blob([{code!r}]))); w.onmessage = (e) => postMessage(e.data);"
    make = {
        "blob": f"new Worker(URL.createObjectURL(new Blob([{code!r}])))",
        "data": f"new Worker('data:text/javascript,' + encodeURIComponent({code!r}))",
        "network": f"new Worker('/w-{kind}.js')",
        "module": f"new Worker('/w-{kind}.js', {{type: 'module'}})",
        "nested": f"new Worker(URL.createObjectURL(new Blob([{json.dumps(nested)}])))",
    }[kind]
    url = site.add(f"/ws-{kind}", f"<!doctype html><p id=o>waiting</p><script>window.w = {make};"
                                  "w.onmessage = (e) => o.textContent = e.data;</script>")
    for gate, expected in ((None, []), (AllowAll(), [kind, f"{kind}-bytes"])):
        received.clear()
        page = await host.open_page(identity=IdentityMode.AGENT, gate=gate)
        try:
            await page.goto(url)
            for _ in range(40):
                if len(received) == len(expected) and (not expected or "echo" in await page.read_text()):
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.3)
            assert received == expected, (kind, gate)
            sent = [r for r in await page.captured_requests() if r.method == "WS" and r.request_body]
            assert [r.held for r in sent] == [gate is None] * 2, sent
        finally:
            await page.close()


@asyncio_module
async def test_a_page_socket_in_an_about_blank_frame_is_routed(
        host: Any, site: LocalSite, sockets: tuple[int, list[str]]) -> None:
    """A fresh frame's own WebSocket goes through the gate too."""

    port, received = sockets
    url = site.add("/blank-frame", f"""<!doctype html><script>const f = document.createElement('iframe');
      document.documentElement.appendChild(f);
      const s = new f.contentWindow.WebSocket('ws://127.0.0.1:{port}/'); s.onopen = () => s.send('sneaky');
      window.stream = typeof WebSocketStream;</script>""")
    page = await host.open_page(identity=IdentityMode.AGENT)
    try:
        await page.goto(url)
        await asyncio.sleep(0.5)
        assert received == [] and await page.pw.evaluate("window.stream") == "undefined"
    finally:
        await page.close()


SPECULATE = """<!doctype html><p>x</p>
<script type="speculationrules">{"prerender":[{"source":"list","urls":["/logout"],"eagerness":"immediate"}],
"prefetch":[{"source":"list","urls":["/items/delete/1"],"eagerness":"immediate"}]}</script>
<div id=host></div><iframe srcdoc="<script>parent.ready=1</script>"></iframe><script>
const s = document.createElement('script'); s.type = 'speculationrules';
s.textContent = JSON.stringify({prefetch: [{source: 'list', urls: ['/items/delete/2'], eagerness: 'immediate'}]});
document.body.appendChild(s);
const t = document.createElement('script'); t.type = 'speculationrules';
t.textContent = JSON.stringify({prefetch: [{source: 'list', urls: ['/items/delete/3'], eagerness: 'immediate'}]});
document.getElementById('host').attachShadow({mode: 'closed'}).appendChild(t);
document.write('<script type="speculationrules">{"prefetch":[{"source":"list","urls":["/items/delete/4"],"eagerness":"immediate"}]}<\\/script>');
</script>"""


@asyncio_module
async def test_speculation_rules_cannot_fetch_past_the_gate(page: Any, site: LocalSite) -> None:
    """Chromium prefetches speculation rules without request interception: they are removed."""

    site.add("/rules.json", '{"prefetch":[{"source":"list","urls":["/items/delete/5"],"eagerness":"immediate"}]}',
             content_type="application/speculationrules+json")
    url = site.add("/speculate", SPECULATE, headers=[("Speculation-Rules", '"/rules.json"')])
    assert (await page.goto(url)).state is PageState.LOADED
    await asyncio.sleep(1.0)
    hit = [h.path for h in site.hits if "delete" in h.path or "logout" in h.path or "rules" in h.path]
    assert hit == [], hit


@asyncio_module
async def test_server_sent_events_are_captured(page: Any, site: LocalSite) -> None:
    """A stream's body never finishes: its messages come from the protocol."""

    site.add("/events", "data: first\n\ndata: second\n\n", content_type="text/event-stream")
    url = site.add("/sse", """<!doctype html><p id=o></p><script>const es = new EventSource('/events');
      es.onmessage = (e) => { o.textContent += e.data + ' '; if (e.data === 'second') es.close(); };</script>""")
    await page.goto(url)
    for _ in range(30):
        if "second" in await page.read_text():
            break
        await asyncio.sleep(0.05)
    stream = next(r for r in await page.captured_requests() if r.resource_type == "eventsource")
    assert stream.response_body == b"data: first\ndata: second\n", stream.response_body


@asyncio_module
async def test_an_approved_post_leaves_once(host: Any, site: LocalSite) -> None:
    """The gate's approval covers one send: clicking again is held."""

    site.add("/pay", "<p>paid")
    url = site.add("/once", FORM)
    gate = ScriptedGate()
    page = await host.open_page(identity=IdentityMode.PERSON_SESSION, gate=gate)
    try:
        await page.goto(url)
        gate.expect("i1", [ExpectedRequest(method="POST", url_pattern="/pay")])
        for _ in range(2):
            pay = find(await page.snapshot(), "Pay")
            await page.act(HumanStep(verb=Verb.CLICK, target=pay.descriptor), pay.handle)
            await page.settle()
            gate.clear("i1")
            await page.goto(url)
        assert len(site.posts("/pay")) == 1 and gate.held
    finally:
        await page.close()
