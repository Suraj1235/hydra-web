"""A page's WebMCP-declared tools are compiled, callable, and ranked above DOM tools.

The page's author knows their own site: a declared tool is trusted as
`declared`, its input schema is used as-is, and it sorts ahead of every tool
Head 2 inferred from the same page. A page without `document.modelContext`
costs one evaluate and adds nothing. These are unit tests with a fake page; the
JavaScript itself is exercised against a real Chromium in
test_a_page_that_declares_webmcp_tools_is_compiled_by_the_browser.py.
"""
from __future__ import annotations

import json

import pytest

from hydra_aci import webmcp

DECLARED = [
    {"name": "add_to_cart", "title": "Add to cart", "description": "Adds a SKU to the cart",
     "inputSchema": {"type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"]},
     "annotations": {"readOnlyHint": False, "untrustedContentHint": False}},
    {"name": "cart total", "description": "Total of the cart", "inputSchema": None,
     "annotations": {"readOnlyHint": True, "untrustedContentHint": True}},
]


class _Page:
    def __init__(self, declared=None, raise_on=None, results=None):
        self.declared = declared
        self.raise_on = raise_on
        self.results = results or {}
        self.calls: list = []

    async def evaluate(self, js, arg=None):
        self.calls.append((js, arg))
        if js == webmcp.JS_WEBMCP_GET_TOOLS:
            if self.raise_on == "get":
                raise RuntimeError("evaluate failed")
            return self.declared
        if js == webmcp.JS_WEBMCP_EXECUTE:
            name, args = arg
            if name not in self.results:
                raise RuntimeError(f"WebMCP tool not found: {name}")
            return self.results[name](args)
        raise AssertionError(js)


@pytest.mark.asyncio
async def test_a_page_without_model_context_yields_nothing_in_one_evaluate():
    page = _Page(declared=None)
    assert await webmcp.probe(page) == []
    assert len(page.calls) == 1


@pytest.mark.asyncio
async def test_a_probe_that_raises_yields_nothing_rather_than_costing_the_mount():
    assert await webmcp.probe(_Page(raise_on="get")) == []
    assert await webmcp.probe(None) == []


@pytest.mark.asyncio
async def test_declared_tools_become_hydra_tools_in_head_2s_shape():
    tools = webmcp.to_tools(await webmcp.probe(_Page(declared=DECLARED)))
    assert [t["name"] for t in tools] == ["webmcp_add_to_cart", "webmcp_cart_total"]
    add = tools[0]
    assert add["parameters"] == {"type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"]}
    assert add["meta"]["action"] == "webmcp_tool" and add["meta"]["source_type"] == "webmcp"
    assert add["meta"]["source_ref"] == "add_to_cart" and add["meta"]["declared"] is True
    assert add["meta"]["read_only"] is False and "may change state" in add["description"]
    total = tools[1]
    assert total["parameters"] == {"type": "object", "properties": {}, "required": []}
    assert total["meta"]["read_only"] is True and total["meta"]["untrusted_content"] is True
    assert "read-only" in total["description"]
    assert all(webmcp.is_webmcp_tool(t) for t in tools)
    assert not webmcp.is_webmcp_tool({"name": "click_x", "meta": {"action": "click", "source_head": "H2"}})


def test_a_flood_of_declared_tools_is_bounded_and_duplicates_collapse():
    many = [{"name": f"t{i}", "description": "d"} for i in range(100)] + [{"name": "t1", "description": "dup"}]
    tools = webmcp.to_tools(many[:webmcp.MAX_DECLARED_TOOLS] + [many[-1]])
    assert len(tools) == webmcp.MAX_DECLARED_TOOLS


@pytest.mark.asyncio
async def test_executing_a_declared_tool_returns_the_pages_word_as_content():
    page = _Page(results={"add_to_cart": lambda args: json.dumps({"ok": True, "cart": [args["sku"]]}),
                          "cart total": lambda args: "$0.00"})
    out = await webmcp.execute(page, "add_to_cart", {"sku": "A1"})
    assert out["success"] is True and out["content"] == '{"ok": true, "cart": ["A1"]}'
    assert out["untrusted"] is True and "add_to_cart" in out["details"]
    assert page.calls[-1] == (webmcp.JS_WEBMCP_EXECUTE, ["add_to_cart", {"sku": "A1"}])
    assert (await webmcp.execute(page, "cart total", None))["content"] == "$0.00"


@pytest.mark.asyncio
async def test_a_tool_the_page_no_longer_declares_is_a_failed_step_not_a_crash():
    out = await webmcp.execute(_Page(results={}), "gone", {})
    assert out["success"] is False and "gone" in out["error"]


def test_declared_tools_rank_above_dom_tools_for_the_same_page():
    from hydra_aci.sdk import HydraSDK
    dom = [{"name": "click_add_to_cart", "description": "Add to cart", "parameters": {}, "meta": {"action": "click", "source_head": "H2"}},
           {"name": "scroll_page", "description": "scroll", "parameters": {}, "meta": {"action": "scroll", "source_head": "H2"}}]
    declared = webmcp.to_tools(DECLARED)
    ranked = HydraSDK._rank_tools_for_goal(dom + declared, "add the SKU A1 to the cart")
    assert [t["name"] for t in ranked[:2]] == ["webmcp_add_to_cart", "webmcp_cart_total"]
    assert {t["name"] for t in ranked} == {t["name"] for t in dom + declared}
