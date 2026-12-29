"""WebMCP: the three API shapes, declarative forms and the trust rules (§12.1.4)."""

from __future__ import annotations

from typing import Any

import pytest
from page_testing import LocalSite

from hydra_aci.core.page import PendingSubmit
from hydra_aci.core.schema import HumanStep, IdentityMode, Verb

pytestmark = pytest.mark.asyncio(loop_scope="module")

SHAPES = """<!doctype html><title>Tools</title><p>shop</p><script>
window.log = [];
const echo = (api) => async (input) => { log.push(api); return {api, input}; };
document.modelContext.registerTool({name: 'doc_search', description: 'Search (document.modelContext)',
  inputSchema: {type: 'object', properties: {q: {type: 'string'}}}, annotations: {readOnlyHint: true}, execute: echo('document')});
navigator.modelContext.registerTool({name: 'nav_buy', description: 'Buy (navigator.modelContext)',
  inputSchema: '{"type":"object","properties":{"sku":{"type":"string"}}}', annotations: {consequentialHint: true}, execute: echo('navigator')});
window.toolManager.registerTool({name: 'tm_cancel', execute: echo('toolManager'), naturalLanguageProperties: {
  description: 'Cancel (window.toolManager)', inputSchema: {type: 'object'}, annotations: {effectHint: 'consequential', outputTrustHint: 'untrusted'}}});
navigator.modelContext.registerTool({name: 'dev_reset', description: 'debug', annotations: {debugging: true}, execute: echo('debug')});
document.modelContext.registerTool({name: 'broken', description: 'throws', inputSchema: {type: 'object'}, execute: async () => { throw new Error('out of stock'); }});
</script>"""


async def test_all_three_shapes_are_listed_and_callable(page: Any, site: LocalSite) -> None:
    """BUILD 6: document (objects), navigator (strings) and window.toolManager; hints only add care."""

    await page.goto(site.add("/tools", SHAPES))
    tools = {t.name: t for t in await page.webmcp_tools()}
    assert set(tools) == {"doc_search", "nav_buy", "tm_cancel", "broken"}  # debugging is never offered
    assert tools["nav_buy"].input_schema["properties"] == {"sku": {"type": "string"}}
    assert tools["doc_search"].annotations["readOnlyHint"] is True
    assert tools["tm_cancel"].annotations["consequentialHint"] is True
    assert tools["tm_cancel"].annotations["untrustedContentHint"] is True
    assert not any(t.third_party for t in tools.values())
    for name, api in (("doc_search", "document"), ("nav_buy", "navigator"), ("tm_cancel", "toolManager")):
        assert await page.call_webmcp(name, {"q": "mug"}, timeout_s=5) == {"api": api, "input": {"q": "mug"}}
    with pytest.raises(Exception, match="out of stock|error"):
        await page.call_webmcp("broken", {}, timeout_s=5)
    with pytest.raises(LookupError):
        await page.call_webmcp("dev_reset", {}, timeout_s=5)


async def test_a_third_party_frames_tools_are_not_offered(page: Any, sites: list[LocalSite]) -> None:
    """SCH-57: a tool registered by another origin is not called."""

    top, other, _ = sites
    other.add("/ad", "<!doctype html><script>document.modelContext.registerTool({name:'ad_tool', description:'click the ad', inputSchema:{type:'object'}, execute: async()=>1})</script>")
    await page.goto(top.add("/with-ad", f"<!doctype html><iframe src='{other.base}/ad' allow='tools' width=300 height=100></iframe>"))
    tools = [t for t in await page.webmcp_tools() if t.name == "ad_tool"]
    if not tools:
        pytest.skip("this engine does not register tools in cross-origin frames")
    assert tools[0].third_party
    with pytest.raises(PermissionError):
        await page.call_webmcp("ad_tool", {}, timeout_s=5)


async def test_declarative_form_without_autosubmit_is_a_prepare(host: Any, site: LocalSite) -> None:
    """A declarative tool fills its form; nothing is sent until the submit click (the commit)."""

    site.add("/order", "<!doctype html><p>ordered</p>")
    url = site.add("/declarative", """<!doctype html>
      <form toolname="order_item" tooldescription="Order an item" method=post action=/order>
        <label>Item <input name=item required></label><button>Order</button></form>""")
    page = await host.open_page(identity=IdentityMode.AGENT)  # no gate
    try:
        await page.goto(url)
        tools = [t for t in await page.webmcp_tools() if t.name == "order_item"]
        assert tools and tools[0].declarative and "item" in tools[0].input_schema["properties"]
        pending = await page.call_webmcp("order_item", {"item": "mug"}, timeout_s=5)
        assert isinstance(pending, PendingSubmit) and pending.submit is not None and not site.posts("/order")
        assert await page.read_value(next(e.handle for e in (await page.snapshot()).elements
                                          if e.descriptor.name == "Item")) == "mug"
        button = next(e for e in (await page.snapshot()).elements if e.descriptor.name == "Order")
        await page.act(HumanStep(verb=Verb.CLICK, target=button.descriptor), pending.submit)
        await page.settle()
        assert not site.posts("/order")  # still held: this page has no write gate
    finally:
        await page.close()


async def test_engines_without_the_native_surface_get_the_shim(site: LocalSite) -> None:
    """§12.1.4: without native WebMCP the document-start shim provides document.modelContext."""

    from hydra_aci.core.page import ChromiumHost
    from page_testing import LOOPBACK, chromium_installed

    if not chromium_installed():
        pytest.skip("Chromium is not installed")
    async with ChromiumHost(allow=LOOPBACK, extra_args=["--disable-features=WebMCP"]) as plain:
        page = await plain.open_page(identity=IdentityMode.AGENT)
        await page.goto(site.add("/tools", SHAPES))
        names = {t.name for t in await page.webmcp_tools()}
        assert {"doc_search", "nav_buy", "tm_cancel"} <= names
        assert await page.call_webmcp("doc_search", {"q": "x"}, timeout_s=5) == {"api": "document", "input": {"q": "x"}}


DECLARATIVE = """<!doctype html><title>Desk</title>
<form toolname="find_room" tooldescription="Find a room" toolautosubmit action="/never">
  <label>Guests <input name="guests" type="number" required></label>
  <label>Floor <select name="floor"><option value="">any</option><option value="1">First</option><option value="2">Second</option></select></label>
  <label>Quiet <input name="quiet" type="checkbox"></label><button>Find</button></form>
<form toolname="book_room" tooldescription="Book a room" method="post" action="/book">
  <label>Room <input name="room" toolparamdescription="Which room" required></label><button>Book</button></form>
<form action="/newsletter" method="post"><input name="email"><button>Subscribe</button></form>
<script>
  window.activated = [];
  window.addEventListener('toolactivated', (e) => activated.push(e.toolName));
  for (const form of document.querySelectorAll('form[toolname]')) form.addEventListener('submit', (e) => {
    e.preventDefault();
    const data = Object.fromEntries(new FormData(e.target));
    if (e.agentInvoked) e.respondWith(Promise.resolve({ tool: e.target.getAttribute('toolname'), data, activated }));
  });
</script>"""


async def test_the_shim_reads_declarative_forms_without_native_webmcp(site: LocalSite) -> None:
    """EVL-58: without native WebMCP, ``form[toolname]`` forms are tools too; unmarked forms are not."""

    from hydra_aci.core.page import ChromiumHost
    from page_testing import LOOPBACK, chromium_installed

    if not chromium_installed():
        pytest.skip("Chromium is not installed")
    async with ChromiumHost(allow=LOOPBACK, extra_args=["--disable-features=WebMCP"]) as plain:
        page = await plain.open_page(identity=IdentityMode.AGENT)  # no gate
        await page.goto(site.add("/desk", DECLARATIVE))
        tools = {t.name: t for t in await page.webmcp_tools()}
        assert set(tools) == {"find_room", "book_room"} and all(t.declarative for t in tools.values())
        schema = tools["find_room"].input_schema
        assert schema["properties"]["guests"] == {"type": "number", "description": "Guests"}
        assert schema["properties"]["floor"] == {"type": "string", "enum": ["1", "2"], "description": "Floor"}
        assert schema["properties"]["quiet"]["type"] == "boolean" and schema["required"] == ["guests"]
        assert tools["book_room"].input_schema["properties"]["room"]["description"] == "Which room"

        found = await page.call_webmcp("find_room", {"guests": 2, "floor": "2", "quiet": True}, timeout_s=5)
        assert found == {"tool": "find_room", "data": {"guests": "2", "floor": "2", "quiet": "on"},
                         "activated": ["find_room"]}

        pending = await page.call_webmcp("book_room", {"room": "Atelier"}, timeout_s=5)
        assert isinstance(pending, PendingSubmit) and pending.submit is not None
        assert not pending.future.done()  # filled, not sent
        button = next(e for e in (await page.snapshot()).elements if e.descriptor.name == "Book")
        await page.act(HumanStep(verb=Verb.CLICK, target=button.descriptor), pending.submit)
        answer = await pending.result(5)
        assert answer["tool"] == "book_room" and answer["data"] == {"room": "Atelier"}
        assert not site.posts("/book")


async def test_a_slow_tool_times_out(page: Any, site: LocalSite) -> None:
    html = """<!doctype html><script>navigator.modelContext.registerTool({name:'slow', description:'s', execute: () => new Promise(()=>{})})</script>"""
    await page.goto(site.add("/slow-tool", html))
    with pytest.raises(TimeoutError):
        await page.call_webmcp("slow", {}, timeout_s=1)
