"""The WebMCP JavaScript runs in a REAL Chromium against a page that polyfills
`document.modelContext` with the spec's exact shape (registerTool / getTools /
executeTool). A stubbed `evaluate` once hid every broken page read in this
codebase, so the probe and the invoke are proven in a browser, not a mock. Skips
when Playwright's Chromium is unavailable, exactly like the other browser tests.
"""
from __future__ import annotations

import json

import pytest

from hydra_aci import webmcp

POLYFILL_PAGE = """<!doctype html><html><head><title>Shop</title></head><body>
<h1>Shop</h1><button id="buy">Buy</button>
<script>
(function () {
  const tools = [];
  document.modelContext = {
    registerTool(tool) { tools.push(tool); return Promise.resolve(); },
    getTools() { return Promise.resolve(tools.slice()); },
    executeTool(tool, input) {
      return Promise.resolve(tool.execute(input || {}, {}))
        .then((v) => (typeof v === 'string' ? v : JSON.stringify(v)));
    },
  };
  document.modelContext.registerTool({
    name: 'add_to_cart', title: 'Add to cart', description: 'Adds a SKU to the cart',
    inputSchema: { type: 'object', properties: { sku: { type: 'string' } }, required: ['sku'] },
    annotations: { readOnlyHint: false },
    execute: async (input) => ({ ok: true, cart: [input.sku] }),
  });
  document.modelContext.registerTool({
    name: 'cart_total', description: 'Total of the cart',
    inputSchema: { type: 'object', properties: {} },
    annotations: { readOnlyHint: true, untrustedContentHint: true },
    execute: async () => '$0.00',
  });
})();
</script></body></html>"""


async def _chromium_page():
    playwright_api = pytest.importorskip("playwright.async_api")
    playwright = await playwright_api.async_playwright().start()
    try:
        chromium = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # noqa: BLE001
        await playwright.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    return playwright, chromium


@pytest.mark.asyncio
async def test_the_probe_and_the_invoke_run_in_a_real_browser():
    playwright, chromium = await _chromium_page()
    try:
        page = await chromium.new_page()
        await page.set_content(POLYFILL_PAGE)
        declared = await webmcp.probe(page)
        assert [t["name"] for t in declared] == ["add_to_cart", "cart_total"], declared
        assert declared[0]["inputSchema"]["required"] == ["sku"]
        assert declared[1]["annotations"] == {"readOnlyHint": True, "untrustedContentHint": True}
        tools = webmcp.to_tools(declared)
        assert [t["name"] for t in tools] == ["webmcp_add_to_cart", "webmcp_cart_total"]

        out = await webmcp.execute(page, "add_to_cart", {"sku": "A1"})
        assert out["success"] is True
        assert json.loads(out["content"]) == {"ok": True, "cart": ["A1"]}
        assert (await webmcp.execute(page, "cart_total", {}))["content"] == "$0.00"
        missing = await webmcp.execute(page, "nope", {})
        assert missing["success"] is False and "nope" in missing["error"]
    finally:
        await chromium.close()
        await playwright.stop()


@pytest.mark.asyncio
async def test_a_plain_page_declares_nothing():
    playwright, chromium = await _chromium_page()
    try:
        page = await chromium.new_page()
        await page.set_content("<html><body><h1>No tools here</h1></body></html>")
        assert await webmcp.probe(page) == []
        out = await webmcp.execute(page, "anything", {})
        assert out["success"] is False and "not available" in out["error"]
    finally:
        await chromium.close()
        await playwright.stop()
