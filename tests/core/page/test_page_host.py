"""The browser host: proxy hook, leak-free shutdown, profiles and refused channels (§16.2)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from page_testing import LOOPBACK, AllowAll, LocalSite, chromium_installed

from hydra_aci.core.ports import BrowserHost, Page
from hydra_aci.core.schema import IdentityMode

asyncio_module = pytest.mark.asyncio(loop_scope="module")

needs_chromium = pytest.mark.skipif(not chromium_installed(), reason="Chromium is not installed")


@needs_chromium
@asyncio_module
async def test_close_leaves_no_browser_process(site: LocalSite) -> None:
    """EXE/13.8.7: no browser process stays alive after its work ends."""

    from hydra_aci.core.page import ChromiumHost

    host = ChromiumHost(allow=LOOPBACK)
    page = await host.open_page(identity=IdentityMode.AGENT)
    await page.goto(site.add("/x", "<!doctype html><p>x"))
    assert host.processes()
    await host.close()
    for _ in range(50):
        if not host.processes():
            break
        await asyncio.sleep(0.1)
    assert host.processes() == []


@needs_chromium
@asyncio_module
async def test_ports_are_satisfied_and_double_close_is_safe(host: Any) -> None:
    page = await host.open_page(identity=IdentityMode.AGENT)
    checked_host: BrowserHost = host
    checked_page: Page = page
    assert checked_host and checked_page
    await page.close()
    await page.close()


class _Proxy(BaseHTTPRequestHandler):
    log: list[str] = []

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:
        type(self).log.append(self.path)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(self.path, timeout=5) as response:
            data = response.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def proxy() -> Iterator[str]:
    _Proxy.log = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@needs_chromium
@asyncio_module
async def test_all_browser_traffic_goes_through_the_proxy_loopback_included(site: LocalSite, proxy: str) -> None:
    """§16.2: the pinning proxy sees every request, so DNS rebinding cannot reach around it."""

    from hydra_aci.core.page import ChromiumHost

    async with ChromiumHost(proxy=proxy) as host:
        page = await host.open_page(identity=IdentityMode.AGENT)
        site.add("/data", "ok", content_type="text/plain")
        url = site.add("/p", "<!doctype html><script>fetch('/data')</script><p>via proxy")
        await page.goto(url)
        await page.settle()
    assert any(entry == url for entry in _Proxy.log) and any(entry.endswith("/data") for entry in _Proxy.log), _Proxy.log


@needs_chromium
@asyncio_module
async def test_service_workers_shared_workers_and_direct_webrtc_are_off(page: Any, site: LocalSite) -> None:
    """Nothing leaves around the routed path: no workers that bypass it, no UDP candidates."""

    site.add("/sw.js", "self.addEventListener('fetch', ()=>{})", content_type="text/javascript")
    html = """<!doctype html><p id=r></p><script>window.run = async () => {
      let sw; try { await navigator.serviceWorker.register('/sw.js'); sw = (await navigator.serviceWorker.getRegistrations()).length } catch (e) { sw = 'refused' }
      const pc = new RTCPeerConnection({iceServers: []}); pc.createDataChannel('x'); const found = [];
      pc.onicecandidate = (e) => e.candidate && found.push(e.candidate.candidate);
      await pc.setLocalDescription(await pc.createOffer());
      await new Promise(r => setTimeout(r, 1500)); pc.close();
      return {sw, shared: typeof SharedWorker, candidates: found.filter(c => !/ relay /.test(c))}; }</script>"""
    await page.goto(site.add("/channels", html))
    result = await page.pw.evaluate("run()")
    assert result["sw"] in ("refused", 0) and result["shared"] == "undefined" and result["candidates"] == [], result


def test_quic_is_disabled_on_the_command_line() -> None:
    from hydra_aci.core.page import ChromiumHost

    args = ChromiumHost().args
    assert "--disable-quic" in args and "--disable-shared-workers" in args
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in args


@needs_chromium
@asyncio_module
async def test_profiles_never_mix_and_a_session_survives_on_disk_privately(
        tmp_path: Path, site: LocalSite) -> None:
    """§13.8/§16.1: agent and person identities and sites have separate jars; state files are 0600."""

    from hydra_aci.core.page import ChromiumHost

    site.add("/login", "<!doctype html>in", headers=[("Set-Cookie", "sid=person; Max-Age=3600; Path=/")])
    site.add("/who", "<!doctype html>who")

    async def cookie(page: Any) -> str:
        await page.goto(site.base + "/who")
        return str(await page.pw.evaluate("document.cookie"))

    async with ChromiumHost(allow=LOOPBACK, profile_dir=tmp_path) as host:
        person = await host.open_page(identity=IdentityMode.PERSON_SESSION, site="shop", gate=AllowAll())
        await person.goto(site.base + "/login")
        agent = await host.open_page(identity=IdentityMode.AGENT, site="shop")
        other = await host.open_page(identity=IdentityMode.PERSON_SESSION, site="bank")
        same = await host.open_page(identity=IdentityMode.PERSON_SESSION, site="shop")
        assert await cookie(agent) == "" and await cookie(other) == "" and await cookie(same) == "sid=person"
    saved = list((tmp_path / "person_session").glob("shop-*.json"))
    assert len(saved) == 1
    if sys.platform != "win32":  # Windows has no owner-only mode bits
        assert saved[0].stat().st_mode & 0o777 == 0o600
    async with ChromiumHost(allow=LOOPBACK, profile_dir=tmp_path) as again:
        page = await again.open_page(identity=IdentityMode.PERSON_SESSION, site="shop")
        assert await cookie(page) == "sid=person"


def test_importing_the_core_does_not_load_the_browser_or_old_stack() -> None:
    """BUILD: hydra_aci.core.* never imports head5_camouflage, challenges or the old orchestrator."""

    code = ("import sys, hydra_aci.core.page, hydra_aci.core.ports\n"
            "bad = [m for m in sys.modules if 'head5' in m or m.startswith('hydra_aci.challenges') "
            "or m.startswith('hydra_aci.runtime') or m in ('hydra_aci.sdk', 'hydra_aci.action_executor')]\n"
            "print(bad)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60)
    assert out.stdout.strip() == "[]"
