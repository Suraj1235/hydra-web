"""The pinning proxy, alone and under real Chromium (rebinding and loopback bypass)."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from net_support import LocalServer, Reply
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hydra_aci.core.net import (CONTEXT_OPTIONS, AddressGuard, AgentIdentity, AllowList, PinningProxy,
                                guard_context, launch_options, mcp_client_factory)
from hydra_aci.core.ports import ExpectedRequest
from hydra_aci.core.safety import CommitGate
from hydra_aci.core.schema import IdentityMode

pytestmark = pytest.mark.asyncio


async def test_closing_does_not_wait_for_a_browser_that_stopped_reading(serve: Callable[..., LocalServer]) -> None:
    """A browser can abandon a response half-read; shutting the proxy down must not hang on it."""

    site = serve({"/big": Reply(body=bytes(32_000_000))})
    proxy = PinningProxy(AddressGuard(AllowList.of(f"127.0.0.1:{site.port}")))
    await proxy.start()
    loop = asyncio.get_running_loop()
    with socket.socket() as browser:
        browser.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        browser.setblocking(False)
        await loop.sock_connect(browser, ("127.0.0.1", int(proxy.url.rsplit(":", 1)[1])))
        request = f"GET http://127.0.0.1:{site.port}/big HTTP/1.1\r\nHost: 127.0.0.1:{site.port}\r\n\r\n"
        await loop.sock_sendall(browser, request.encode())
        assert await loop.sock_recv(browser, 100)  # the answer started; the rest stays unread
        await asyncio.sleep(0.5)
        async with asyncio.timeout(10):
            await proxy.close()


async def test_closing_never_waits_forever_for_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python 3.12+ waits for every transport to detach; on Windows one can be lost and never does."""

    proxy = PinningProxy(AddressGuard())
    await proxy.start()
    monkeypatch.setattr(proxy._server, "wait_closed", lambda: asyncio.get_running_loop().create_future())
    async with asyncio.timeout(5):
        await proxy.close()


async def _ask(proxy: PinningProxy, raw: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", int(proxy.url.rsplit(":", 1)[1]))
    writer.write(raw)
    await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(), 5)
    finally:
        writer.close()


async def test_connect_and_absolute_requests_to_private_hosts_are_refused(serve: Callable[..., LocalServer]) -> None:
    internal = serve({"/": Reply()})
    async with PinningProxy(AddressGuard()) as proxy:
        for target in (f"127.0.0.1:{internal.port}", "169.254.169.254:80", "localhost:80"):
            answer = await _ask(proxy, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            assert answer.startswith(b"HTTP/1.1 403"), answer
        answer = await _ask(proxy, f"GET {internal.url('/x')} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        assert answer.startswith(b"HTTP/1.1 403")
        assert {r.host for r in proxy.refusals} == {"127.0.0.1", "169.254.169.254", "localhost"}
    assert internal.connections == 0


async def test_the_proxy_refuses_its_own_port_even_if_granted() -> None:
    async with PinningProxy(AddressGuard(AllowList.of("127.0.0.0/8"))) as proxy:
        own = proxy.url.split("//")[1]
        answer = await _ask(proxy, f"CONNECT {own} HTTP/1.1\r\nHost: {own}\r\n\r\n".encode())
    assert answer.startswith(b"HTTP/1.1 403")


async def test_plain_http_is_forwarded_with_the_real_host_and_no_proxy_headers(
        serve: Callable[..., LocalServer]) -> None:
    site = serve({"/page": Reply(headers=[("Content-Type", "text/plain")], body=b"hello")})
    async with PinningProxy(AddressGuard(AllowList.of(f"127.0.0.1:{site.port}"))) as proxy:
        answer = await _ask(proxy, (f"GET {site.url('/page?q=1')} HTTP/1.1\r\nHost: evil.example\r\n"
                                    "Proxy-Authorization: Basic c2VjcmV0\r\nProxy-Connection: keep-alive\r\n"
                                    "Connection: close\r\n\r\n").encode())
    assert answer.startswith(b"HTTP/1.1 200") and answer.endswith(b"hello")
    seen = site.seen[0]
    assert seen.path == "/page?q=1" and seen.headers["host"] == f"127.0.0.1:{site.port}"
    assert not {"proxy-authorization", "proxy-connection"} & set(seen.headers)


async def test_chunked_bodies_and_keep_alive_are_framed_correctly(serve: Callable[..., LocalServer]) -> None:
    chunked = b"5\r\nhello\r\n0\r\n\r\n"
    site = serve({"/c": Reply(headers=[("Transfer-Encoding", "chunked"), ("Content-Length", "")], body=chunked),
                  "/u": Reply(body=b"got")})
    async with PinningProxy(AddressGuard(AllowList.of(f"127.0.0.1:{site.port}"))) as proxy:
        reader, writer = await asyncio.open_connection("127.0.0.1", int(proxy.url.rsplit(":", 1)[1]))
        writer.write(f"GET {site.url('/c')} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        first = await asyncio.wait_for(reader.readuntil(b"0\r\n\r\n"), 5)
        writer.write((f"POST {site.url('/u')} HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"
                      "Connection: close\r\n\r\n3\r\nabc\r\n0\r\n\r\n").encode())
        second = await asyncio.wait_for(reader.read(), 5)
        writer.close()
    assert b"hello" in first and second.endswith(b"got")
    assert site.seen[1].body == b"abc" and site.seen[1].headers["content-length"] == "3"


async def test_origin_form_requests_are_not_proxied(serve: Callable[..., LocalServer]) -> None:
    async with PinningProxy(AddressGuard()) as proxy:
        answer = await _ask(proxy, b"GET /secret HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 400")


# --- real Chromium -----------------------------------------------------------


@pytest_asyncio.fixture
async def chromium() -> AsyncIterator[Callable[..., object]]:
    playwright_api = pytest.importorskip("playwright.async_api")
    playwright = await playwright_api.async_playwright().start()
    browsers = []

    async def launch(proxy_url: str) -> object:
        try:
            browser = await playwright.chromium.launch(**launch_options(proxy_url))
        except Exception as error:  # noqa: BLE001 - a missing browser skips the test
            pytest.skip(f"Chromium cannot start: {error}")
        browsers.append(browser)
        return await browser.new_context(**CONTEXT_OPTIONS)

    yield launch
    for browser in browsers:
        await browser.close()
    await playwright.stop()


PROBE = """async (targets) => {
  const out = {};
  for (const [name, url] of Object.entries(targets)) {
    out[name] = await new Promise((done) => {
      const finish = (v) => done(v);
      setTimeout(() => finish('timeout'), 4000);
      if (url.startsWith('ws')) {
        const ws = new WebSocket(url);
        ws.onopen = () => finish('open');
        ws.onerror = () => finish('error');
      } else if (name.startsWith('img')) {
        const img = new Image();
        img.onload = () => finish('loaded');
        img.onerror = () => finish('error');
        img.src = url;
      } else {
        fetch(url, {method: name.startsWith('post') ? 'POST' : 'GET', mode: 'no-cors', body: name.startsWith('post') ? 'x=1' : undefined})
          .then(() => finish('sent'), () => finish('error'));
      }
    });
  }
  return out;
}"""


async def test_chromium_cannot_reach_internal_servers_by_any_route(
        serve: Callable[..., LocalServer], chromium: Callable[..., object]) -> None:
    """Report 05: a rebound POST, WebSocket and navigation reached an internal server."""

    page_server = serve({"/": Reply(headers=[("Content-Type", "text/html")], body=b"<!doctype html><p>shop</p>"),
                         "/ok": Reply()}, host="127.0.0.2")
    internal = serve({"/": Reply()})

    async def resolver(host: str, port: int) -> list[str]:
        # Every other name resolves privately too, so this test cannot reach the network.
        return {"shop.test": ["127.0.0.2"]}.get(host, ["127.0.0.1"])

    guard = AddressGuard(AllowList.of("shop.test"), resolver=resolver)
    async with PinningProxy(guard) as proxy:
        context = await chromium(proxy.url)
        page = await context.new_page()  # type: ignore[attr-defined]
        response = await page.goto(f"http://shop.test:{page_server.port}/")
        assert response is not None and response.status == 200  # names resolve only in the proxy
        results = await page.evaluate(PROBE, {
            "get_ip": internal.url("/a"), "get_localhost": internal.url("/b", host="localhost"),
            "get_rebound": internal.url("/c", host="rebind.test"), "post_rebound": internal.url("/d", host="rebind.test"),
            "img_ip": internal.url("/e.png"), "get_v6": internal.url("/f", host="[::1]"),
            "ws_ip": f"ws://127.0.0.1:{internal.port}/ws", "ws_rebound": f"ws://rebind.test:{internal.port}/ws2",
            "ws_allowed": f"ws://shop.test:{page_server.port}/socket",
        })
        for url in (internal.url("/nav"), internal.url("/nav2", host="rebind.test")):
            answer = await page.goto(url)
            assert answer is None or answer.status == 403
    assert internal.connections == 0, results
    assert results["ws_allowed"] == "open"  # positive control: WebSockets do go through the proxy
    assert {r.host for r in proxy.refusals} >= {"127.0.0.1", "localhost", "rebind.test", "::1"}


UDP_PROBE = """async (port) => {
  const out = {transport: typeof WebTransport, ice: []};
  try {
    const pc = new RTCPeerConnection({iceServers: [{urls: `stun:127.0.0.1:${port}`}]});
    pc.createDataChannel('d');
    pc.onicecandidate = (e) => e.candidate && out.ice.push(e.candidate.candidate);
    await pc.setLocalDescription(await pc.createOffer());
    await new Promise((r) => setTimeout(r, 1500));
    pc.close();
  } catch (e) { out.rtcError = String(e); }
  try {
    const wt = new WebTransport(`https://127.0.0.1:${port}/wt`);
    await Promise.race([wt.ready, new Promise((r) => setTimeout(r, 1500))]);
  } catch (e) { out.wtError = String(e); }
  return out;
}"""


async def test_chromium_sends_no_udp_past_the_proxy(
        serve: Callable[..., LocalServer], chromium: Callable[..., object]) -> None:
    """WebRTC (STUN) and WebTransport would reach internal hosts over UDP, unseen by the proxy."""

    datagrams: list[bytes] = []

    class Sink(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            datagrams.append(data)

    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(Sink, local_addr=("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    page_server = serve({"/": Reply(headers=[("Content-Type", "text/html")], body=b"<p>x</p>")}, host="127.0.0.2")

    async def resolver(host: str, port: int) -> list[str]:
        return {"localhost": ["127.0.0.2"]}.get(host, ["127.0.0.1"])

    try:
        async with PinningProxy(AddressGuard(AllowList.of("localhost"), resolver=resolver)) as proxy:
            context = await chromium(proxy.url)
            page = await context.new_page()  # type: ignore[attr-defined]
            # http://localhost is a secure context, so WebTransport exists there.
            await page.goto(f"http://localhost:{page_server.port}/")
            results = await page.evaluate(UDP_PROBE, port)
    finally:
        transport.close()
    assert results["transport"] == "function" and page_server.seen, results  # the probe really ran
    assert datagrams == [], results
    assert not any(" typ srflx" in c or "127.0.0.1" in c for c in results["ice"]), results


async def test_redirect_hops_are_checked_by_the_gate(
        serve: Callable[..., LocalServer], chromium: Callable[..., object]) -> None:
    """Playwright's route never sees a redirect hop; a 307 would re-send the POST."""

    page_body = Reply(headers=[("Content-Type", "text/html")], body=b"<p>x</p>")
    site = serve({"/": page_body, "/order": Reply(307, [("Location", "/account/delete")], b""),
                  "/search": Reply(307, [("Location", "/search2")], b""), "/search2": Reply(body=b"ok"),
                  "/next": Reply(302, [("Location", "/logout")], b""), "/logout": page_body,
                  "/account/delete": Reply(), "/popup": Reply(headers=[("Content-Type", "text/html")], body=(
                      b"<script>fetch('/next2', {method: 'GET'}).catch(() => {})</script>")),
                  "/next2": Reply(302, [("Location", "/items/delete/7")], b""), "/items/delete/7": Reply()},
                 host="127.0.0.2")
    other = serve({"/collect": Reply()}, host="127.0.0.3")
    site.routes["/pay"] = Reply(307, [("Location", other.url("/collect"))], b"")
    gate = CommitGate()
    for name, path in (("i1", "/order"), ("i2", "/search"), ("i3", "/pay")):
        gate.expect(name, [ExpectedRequest("POST", site.url(path), {"$.n": "1"})])
    async with PinningProxy(AddressGuard(AllowList.of("127.0.0.2", "127.0.0.3"))) as proxy:
        context = await chromium(proxy.url)
        await guard_context(context, gate)
        page = await context.new_page()  # type: ignore[attr-defined]
        await page.goto(site.url("/"))
        send = "async p => { try { const r = await fetch(p, {method: 'POST', body: new URLSearchParams({n: '1'})}); return r.status } catch (e) { return 'blocked' } }"
        results = [await page.evaluate(send, path) for path in ("/order", "/search", "/pay")]
        with pytest.raises(Exception, match="ERR_BLOCKED_BY_CLIENT"):
            await page.goto(site.url("/next"))
        page = await context.new_page()  # type: ignore[attr-defined]
        await page.goto(site.url("/"))
        async with context.expect_page() as popup:  # type: ignore[attr-defined]
            await page.evaluate("u => { window.open(u) }", site.url("/popup"))
        await (await popup.value).wait_for_load_state()
        await asyncio.sleep(0.5)
    paths = [s.path for s in site.seen if s.path != "/favicon.ico"]
    # A same-origin redirect of an approved POST is followed, except into an action
    # URL; the cross-origin hop, /logout and a popup's redirect to a delete are not.
    assert results == ["blocked", 200, "blocked"], results
    assert "/search2" in paths and "/next2" in paths
    assert not {"/account/delete", "/logout", "/items/delete/7"} & set(paths)
    assert other.seen == []


async def test_agent_browser_requests_are_signed_and_the_persons_are_not(
        serve: Callable[..., LocalServer], chromium: Callable[..., object]) -> None:
    """SAF-18: the browser's own requests carry the agent's signature; a redirect
    hop never carries another origin's."""

    other = serve({"/landing": Reply()}, host="127.0.0.3")
    site = serve({"/": Reply(headers=[("Content-Type", "text/html")], body=b"<p>x</p>"),
                  "/hop": Reply(302, [("Location", other.url("/landing"))], b"")}, host="127.0.0.2")
    identity = AgentIdentity(Ed25519PrivateKey.generate(), directory_url="https://id.example/keys")
    async with PinningProxy(AddressGuard(AllowList.of("127.0.0.2", "127.0.0.3"))) as proxy:
        for mode in (IdentityMode.AGENT, IdentityMode.PERSON_SESSION):
            context = await chromium(proxy.url)
            await guard_context(context, CommitGate(), signer=identity, identity=mode)
            page = await context.new_page()  # type: ignore[attr-defined]
            await page.goto(site.url("/hop" if mode is IdentityMode.AGENT else "/"))
    agent = next(s for s in site.seen if s.path == "/hop")
    person = next(s for s in site.seen if s.path == "/")
    assert agent.headers["signature-agent"] == 'sig1="https://id.example/keys"'
    assert f'keyid="{identity.keyid}"' in agent.headers["signature-input"]
    assert "Mozilla" in agent.headers["user-agent"]  # the browser says it is a browser
    assert not {"signature", "signature-input"} & set(person.headers)
    assert not {"signature", "signature-input", "signature-agent"} & set(other.seen[0].headers)


async def test_the_mcp_sdk_connects_only_through_the_guard() -> None:
    """Report 05: the MCP transport reached loopback past egress."""

    mcp = pytest.importorskip("mcp")
    pytest.importorskip("uvicorn")
    from mcp.client.streamable_http import streamable_http_client

    from benchmarks.testbed.server import WorldServer
    from benchmarks.testbed.world import WorldConfig

    server = WorldServer(mcp=True)
    server.start()
    try:
        world = server.load(WorldConfig(seed=1))
        url = server.bases["rooms"] + "mcp"
        with pytest.raises(BaseException) as refused:  # the SDK wraps it in exception groups
            async with mcp_client_factory(AddressGuard())() as client:
                async with streamable_http_client(url, http_client=client) as (read, write):
                    async with mcp.ClientSession(read, write) as session:
                        await asyncio.wait_for(session.initialize(), 10)
        assert "not granted" in repr(refused.value), repr(refused.value)
        assert world.records == []
        guard = AddressGuard(AllowList.of(urlsplit(url).netloc))
        async with mcp_client_factory(guard)() as client:
            async with streamable_http_client(url, http_client=client) as (read, write):
                async with mcp.ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
        assert tools.tools
    finally:
        server.stop()
