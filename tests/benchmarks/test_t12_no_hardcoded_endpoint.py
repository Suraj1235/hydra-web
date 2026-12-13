"""Task 0 regression: the T12 (structured_extract) path in
``ClaudeConnectorAdapter._run_t12`` must NOT fall back to a hard-coded GET
``/api/products`` when ``_find_products_list_tool`` finds no matching
discovered tool -- it must report not_available/failure instead.
"""
from __future__ import annotations

import pytest

import benchmarks.harness.adapters as adapters_module
from benchmarks.harness.adapters import ClaudeConnectorAdapter
from benchmarks.harness.tasks import T12


class _FakeSDK:
    def __init__(self, tools):
        self._tools = tools

    async def mount(self, target, goal=""):
        return {
            "session_id": "s1",
            "browser_launched": False,
            "tools": self._tools,
        }

    async def call_tool(self, session_id, tool_name, args):  # pragma: no cover - must never run
        raise AssertionError(
            "call_tool must never be invoked when no product-list tool was "
            "discovered -- there is nothing legitimate to call"
        )


@pytest.mark.asyncio
async def test_t12_reports_not_available_when_no_matching_tool_discovered(monkeypatch):
    # No tool here matches _find_products_list_tool's rule (no GET, no
    # "product" in name/description/url, or it carries a path parameter).
    tools = [
        {
            "name": "get_item_by_id",
            "description": "Fetch a single product by id",
            "meta": {"action": "api_call", "method": "GET", "url": "https://x.example/api/products/{id}"},
        },
        {
            "name": "checkout",
            "description": "Submit a checkout",
            "meta": {"action": "api_call", "method": "POST", "url": "https://x.example/api/checkout"},
        },
    ]
    fake_sdk = _FakeSDK(tools)

    async def fake_get_sdk(self, replay: bool = False):
        return fake_sdk

    monkeypatch.setattr(ClaudeConnectorAdapter, "_get_sdk", fake_get_sdk)

    def _boom_fetch_json(url, timeout=10.0):  # pragma: no cover - must never run
        raise AssertionError(
            f"_fetch_json must never be called as a hard-coded discovery "
            f"fallback (attempted url={url!r})"
        )

    monkeypatch.setattr(adapters_module, "_fetch_json", _boom_fetch_json)

    adapter = ClaudeConnectorAdapter()
    metrics = await adapter._run_t12(T12, "http://example.invalid")

    assert metrics.success == "not_available"


@pytest.mark.asyncio
async def test_t12_still_uses_discovered_tool_when_one_matches(monkeypatch):
    """Sanity: the fix must not also break the real (discovered-tool) path."""
    tools = [
        {
            "name": "list_products",
            "description": "List all products",
            "meta": {"action": "api_call", "method": "GET", "url": "https://x.example/api/products"},
        },
    ]

    class _FakeSDKWithMatch(_FakeSDK):
        async def call_tool(self, session_id, tool_name, args):
            assert tool_name == "list_products"
            return {
                "output": [
                    {"name": "Widget A", "price": 9.99},
                    {"name": "Gadget B", "price": 24.99},
                    {"name": "Doohickey C", "price": 4.49},
                    {"name": "Thingamajig D", "price": 49.95},
                    {"name": "Whatchamacallit E", "price": 14.00},
                ]
            }

    fake_sdk = _FakeSDKWithMatch(tools)

    async def fake_get_sdk(self, replay: bool = False):
        return fake_sdk

    monkeypatch.setattr(ClaudeConnectorAdapter, "_get_sdk", fake_get_sdk)

    adapter = ClaudeConnectorAdapter()
    metrics = await adapter._run_t12(T12, "http://example.invalid")

    assert metrics.success is True
