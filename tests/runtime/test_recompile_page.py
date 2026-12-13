"""WS4a: the recompile_page meta-tool -- the driver's "reprint the menu" button.

Re-scans the CURRENT live page and rebuilds the tool list (refresh_schemas with
settle + a sniffer re-merge to pick up XHR endpoints captured since mount), so a
late-hydrated widget or SPA route change becomes reachable instead of the driver
being stuck with a stale menu. Browser sessions only; bounded per session.
"""
from __future__ import annotations

import importlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from hydra_aci.sdk import HydraSDK


def _orch(sdk):
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    o = mod.RuntimeOrchestrator(sdk)
    o.close = AsyncMock(return_value={"status": "closed"})
    return o


def _browser_session():
    enclave = MagicMock()
    enclave.page = MagicMock()
    return {
        "session_id": "s",
        "target": "https://spa.example",
        "goal": "click the late-hydrated buy button",
        "enclave": enclave,
        "_registry_seed_tools": [{"name": "a"}, {"name": "b"}],
    }


@pytest.mark.asyncio
async def test_recompile_page_browserless_errors_gracefully():
    sdk = HydraSDK()
    orch = _orch(sdk)
    sdk.refresh_schemas = AsyncMock()
    session = {"session_id": "s", "target": "https://x", "goal": "g"}  # no enclave/page
    result = await orch._recompile_page("s", session)
    assert result["success"] is False
    assert "browser" in result["error"].lower()
    sdk.refresh_schemas.assert_not_awaited()


@pytest.mark.asyncio
async def test_recompile_page_refreshes_with_settle_and_remerges_sniffer():
    sdk = HydraSDK()
    orch = _orch(sdk)
    sdk.refresh_schemas = AsyncMock()
    sdk._merge_sniffer_tools = MagicMock(return_value=True)
    sdk._sync_session_capabilities = MagicMock()
    session = _browser_session()
    session["_last_element_map"] = {1: "stale"}

    result = await orch._recompile_page("s", session)

    assert result["success"] is True
    assert result["tool_count"] == 2
    sdk.refresh_schemas.assert_awaited_once()
    _, kwargs = sdk.refresh_schemas.await_args
    assert kwargs.get("settle") is True, "recompile must settle before recompiling the AXTree"
    sdk._merge_sniffer_tools.assert_called_once_with("s")
    # a sniffer re-merge added tools -> must re-sync the registry
    sdk._sync_session_capabilities.assert_called_once_with("s")
    # stale visual marks are invalidated (a rebuilt page invalidates old indices)
    assert "_last_element_map" not in session


@pytest.mark.asyncio
async def test_recompile_page_budget_caps_at_three():
    sdk = HydraSDK()
    orch = _orch(sdk)
    sdk.refresh_schemas = AsyncMock()
    sdk._merge_sniffer_tools = MagicMock(return_value=False)
    sdk._sync_session_capabilities = MagicMock()
    session = _browser_session()

    for _ in range(orch._MAX_RECOMPILE_PAGE_CALLS):
        r = await orch._recompile_page("s", session)
        assert r["success"] is True
    over = await orch._recompile_page("s", session)
    assert over["success"] is False
    assert "budget" in over["error"].lower()
    assert sdk.refresh_schemas.await_count == orch._MAX_RECOMPILE_PAGE_CALLS


@pytest.mark.asyncio
async def test_call_tool_bypass_dispatches_recompile_page():
    from hydra_aci.runtime.registry import CapabilityRegistry

    sdk = HydraSDK()
    orch = _orch(sdk)
    session = _browser_session()
    # a real (empty) registry so call_tool clears its registry gate; recompile_page
    # is never seeded, so entry resolution misses and the bypass must fire.
    session["capability_registry"] = CapabilityRegistry.build([])
    sdk.kernel.sessions["s"] = session
    orch._recompile_page = AsyncMock(return_value={"success": True, "tool_count": 7})

    result = await orch.call_tool("s", "recompile_page", {})

    orch._recompile_page.assert_awaited_once()
    assert result["tool_count"] == 7


def test_helper_tools_includes_recompile_page():
    from hydra_aci.heads.head4_schema import _helper_tools

    tools = _helper_tools()
    names = [t["name"] for t in tools]
    assert "recompile_page" in names, f"recompile_page missing from helper tools: {names}"
    rc = next(t for t in tools if t["name"] == "recompile_page")
    assert rc["meta"]["action"] == "recompile_page"
    # Was `properties == {}` ("no args"). It now advertises an OPTIONAL `query`
    # so the driver can re-rank the rebuilt list and reach tools the token budget
    # dropped; calling it with no arguments must still be valid.
    assert set(rc["parameters"]["properties"]) == {"query"}
    assert not rc["parameters"].get("required")
