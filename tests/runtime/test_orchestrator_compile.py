import importlib
from unittest.mock import AsyncMock

import pytest

from hydra_aci.sdk import HydraSDK


def _structured_discovery() -> dict:
    tool = {
        "name": "list_products",
        "description": "List products from the public catalog",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://shop.example/api/products",
            "source_type": "openapi",
        },
    }
    return {"api_found": True, "fallback_tools": [tool]}


@pytest.mark.asyncio
async def test_compile_uses_sufficient_structured_discovery_without_execution_or_browser():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    discovery = _structured_discovery()
    sdk._scout = AsyncMock(return_value=(discovery, None))
    sdk._launch = AsyncMock(side_effect=AssertionError("browser acquisition is unnecessary"))
    sdk.executor.execute = AsyncMock(side_effect=AssertionError("compile must not execute"))

    try:
        result = await orchestrator.compile(
            "https://shop.example",
            goal="list products",
        )
    finally:
        await sdk.stop()

    assert result["status"] == "compiled"
    assert result["browser_launched"] is False
    assert len(result["capabilities"]) == 1
    assert result["capabilities"][0]["name"] == "list_products"
    assert result["capabilities"][0]["capability_id"]
    assert result["session_id"] not in sdk.kernel.sessions
    sdk._launch.assert_not_awaited()
    sdk.executor.execute.assert_not_awaited()
