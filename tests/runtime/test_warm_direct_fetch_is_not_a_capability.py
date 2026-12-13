"""A warm-cached direct-fetch tool is a page SNAPSHOT, not a capability.

`_drop_foreign_direct_fetch`'s own docstring says it: a direct-fetch tool "embeds
one page's entire text in meta.app_data". Serving that from the warm profile
replays whatever the page looked like when it was cached -- and bypasses every
freshness and quality check the ladder performs on a live fetch.

Live cost, measured. Before the SPA-shell fix, kayak.co.in cached a direct-fetch
tool holding the un-rendered React shell. Afterwards `_looks_like_spa` correctly
rejected that shell and `_direct_structured_fetch` returned None -- yet mounts kept
returning 1 tool with no browser, because the cached SNAPSHOT satisfied the
structured rung before the SPA check was ever consulted. `mounted` was non-None, so
even browser_fallback() was never reached. The same mount against a fresh archive
gave 71 tools and a real browser.

So a warm direct-fetch entry is dropped and re-acquired live. The target's own
direct fetch is re-derived downstream (the code comment above the drop site already
relies on exactly that), so this does not escalate to a browser when the page is
genuinely static -- which the browserless assertions in
test_warm_mount_direct_fetch_duplicate.py continue to guard.
"""
from __future__ import annotations

import importlib

orch = importlib.import_module("hydra_aci.runtime.orchestrator")


def _direct_fetch_tool(url: str, payload: str) -> dict:
    return {
        "name": "direct_fetch_data",
        "description": "fetch this page",
        "meta": {
            "action": "static_data_query",
            "app_data_type": "direct_fetch",
            "app_data_url": url,
            "app_data": payload,
        },
    }


def _api_tool() -> dict:
    return {
        "name": "list_products",
        "description": "domain-level API",
        "meta": {"action": "api_call", "method": "GET"},
    }


TARGET = "https://spa.example/results?x=1"


def test_a_warm_snapshot_for_the_SAME_url_is_dropped():
    """This is the kayak case: same url, so the foreign-drop keeps it today."""
    kept = orch._drop_warm_direct_fetch([_direct_fetch_tool(TARGET, "stale shell")])
    assert kept == [], "a cached page snapshot was offered instead of a live fetch"


def test_domain_level_api_tools_are_kept():
    """Only direct-fetch entries are url-specific -- API tools must survive."""
    kept = orch._drop_warm_direct_fetch([_api_tool(), _direct_fetch_tool(TARGET, "x")])
    assert [t["name"] for t in kept] == ["list_products"]


def test_a_non_direct_fetch_static_tool_is_kept():
    """static_data_query WITHOUT the direct_fetch marker is a real page tool."""
    embedded = {
        "name": "app_state_query",
        "meta": {"action": "static_data_query", "app_data_type": "embedded_app_state"},
    }
    assert orch._drop_warm_direct_fetch([embedded]) == [embedded]


def test_empty_and_malformed_inputs_are_safe():
    assert orch._drop_warm_direct_fetch([]) == []
    assert orch._drop_warm_direct_fetch(None) == []
    assert orch._drop_warm_direct_fetch([None, "junk"]) == []


def test_the_foreign_url_drop_still_exists_for_the_discovery_branch():
    """Fresh discovery tools keep their existing url-scoped filtering."""
    tools = [_direct_fetch_tool("https://other.example/a", "x")]
    assert orch._drop_foreign_direct_fetch(tools, TARGET) == []


def _embedded_app_data_tool(url: str, payload: dict) -> dict:
    """The shape Head 1 actually mints for __NEXT_DATA__ and friends
    (`head1_scout.py`), which carries `app_data_url` exactly like a direct
    fetch does -- but a DIFFERENT `app_data_type`."""
    return {
        "name": "static_data_query",
        "meta": {
            "action": "static_data_query",
            "app_data_type": "embedded_app_state",
            "app_data_name": "__NEXT_DATA__",
            "app_data_url": url,
            "app_data": payload,
        },
    }


def test_another_pages_embedded_app_data_is_dropped_too():
    """The same defect class at a second tool shape. The guard exempted
    everything that is not `direct_fetch` as "legitimately domain-level" -- but
    a page's __NEXT_DATA__ is the most page-specific payload there is:
    /product/123's embedded state describes product 123, and a warm mount of
    /product/456 inherited it under the same tool name.

    What makes a tool page-specific is that it CARRIES a payload captured from
    a particular URL, not which label that capture was filed under.
    """
    foreign = _embedded_app_data_tool(
        "https://shop.example/product/123", {"product": {"sku": 123, "price": "9.99"}}
    )

    kept = orch._drop_foreign_direct_fetch([foreign], "https://shop.example/product/456")

    assert kept == [], "product 123's embedded state was offered as product 456's"


def test_this_pages_embedded_app_data_survives():
    tool = _embedded_app_data_tool(TARGET, {"ok": True})
    assert orch._drop_foreign_direct_fetch([tool], TARGET) == [tool]


def test_a_tool_with_no_captured_payload_is_never_dropped():
    """An API tool naming an ENDPOINT in app_data_url carries no capture of its
    own, so there is nothing that could belong to the wrong page."""
    api = {
        "name": "list_products",
        "meta": {"action": "api_call", "app_data_url": "https://shop.example/api/v1/products"},
    }
    assert orch._drop_foreign_direct_fetch([api], "https://shop.example/product/456") == [api]
