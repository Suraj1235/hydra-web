"""Per-framework adapter end-to-end proofs (Task 16, Agent E2E).

Gap this file closes
--------------------
``tests/test_adapters_refactor_{core,edge,frameworks}.py`` and
``test_adapter_base.py`` exercise adapter *shape*/metadata logic against
mocked ``ActionExecutor``/session doubles. None of them drive a REAL
compiled :class:`~hydra_aci.capabilities.CapabilityDescriptor` all the way
through a framework-native tool object into a real (deterministic)
capability execution and check the returned data is correct.

For every framework adapter under ``hydra_aci/adapters/`` this module:

1. Builds one REAL ``CapabilityDescriptor`` + ``ExecutableCapability`` via
   the production ``executable_from_legacy_tool`` -> ``CapabilityRegistry``
   path (the same path every adapter's ``_session_tool_descriptors`` uses).
2. Produces the adapter's framework-native tool spec from that real
   descriptor and asserts the canonical name/description/input_schema and
   redaction-safe hydra-meta round-trip faithfully into the native envelope.
3. Where the adapter exposes an execution surface (``execute_action``,
   ``create_functions``, ``create_crewai_tools``, LangChain
   ``StructuredTool``, or MCP ``call_tool``), calls it against the real
   ``ActionExecutor`` + a deterministic ``static_data_query`` capability
   (no browser, no network) and asserts the exact data returned.
4. Where a framework package is not installed, skips with an explicit
   reason (mirrors the ``CREWAI_AVAILABLE``/``LANGCHAIN_AVAILABLE`` guard
   pattern already used throughout the adapter test suite).

No production code is modified by this file. If a genuine equivalence gap
were found here, the fix would land in ``hydra_aci/adapters/base.py`` or the
specific adapter — none was needed: every adapter's execution path already
funnels through :meth:`~hydra_aci.adapters.base.BaseAdapter._execute_and_refresh`
(or, for MCP, the same method under a protocol envelope), which resolves
tools exclusively via ``CapabilityRegistry`` (see
``test_adapter_base.py::test_existing_registry_is_the_only_listing_and_execution_authority``).
"""

from __future__ import annotations

import json
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock

import pytest

from hydra_aci.runtime.bindings import executable_from_legacy_tool
from hydra_aci.runtime.registry import CapabilityRegistry


# ---------------------------------------------------------------------------
# Shared fixtures — one real descriptor/registry per test, real ActionExecutor
# ---------------------------------------------------------------------------


def _make_static_tool(name: str = "lookup_catalog") -> Dict[str, Any]:
    """A legacy-tool dict that compiles into a real, deterministic capability.

    ``static_data_query`` is READ_ONLY and executes with no page/network —
    ideal for a genuinely-executed (not mocked) capability in a unit test.
    """
    return {
        "name": name,
        "description": "Look up entries in the static product catalog",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Dot-path into the static catalog payload",
                },
            },
            "required": [],
        },
        "meta": {
            "action": "static_data_query",
            "app_data": {
                "products": [{"id": 1, "name": "Widget", "price": 9.99}],
            },
            "source_head": "H1",
            "source_type": "embedded_app_data",
        },
    }


def _make_capability_dict() -> Dict[str, Any]:
    """Raw canonical-capability dict fixture with secret-bearing raw metadata.

    Fed through ``from_capabilities`` (the non-``CapabilityDescriptor``
    branch of ``BaseAdapter._capability_to_tool_descriptor``) to prove the
    native envelope carries the canonical name/schema faithfully while
    redacting secrets — the same fixture shape already used by
    ``test_adapter_base.py`` and ``test_adapters_refactor_frameworks.py``.
    """
    return {
        "id": "cap_search_products",
        "name": "shop.example__search_products",
        "namespace": "shop.example",
        "tool_name": "search_products",
        "description": "Search the static product catalog",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search term"},
            },
            "required": [],
        },
        "source_type": "embedded_app_data",
        "auth_required": False,
        "side_effect": "read",
        "confidence": 0.88,
        "verifier": {"type": "schema", "checks": ["query"]},
        "fallback_chain": [],
        "redaction_policy": {"sensitive_input_fields": ["session_token"]},
        "meta": {
            "source_head": "H1",
            "source_type": "embedded_app_data",
            "url": "https://api.shop.example/products?token=HYDRA_CANARY_SECRET",
            "headers": {"Authorization": "Bearer HYDRA_CANARY_SECRET"},
            "post_data": {"secret": "HYDRA_CANARY_SECRET"},
        },
    }


def _build_real_session(tool: Dict[str, Any]):
    """Compile *tool* into a real ExecutableCapability + CapabilityRegistry."""
    entry = executable_from_legacy_tool(
        tool,
        namespace="fixture.shop",
        origin="https://fixture.shop.example",
    )
    registry = CapabilityRegistry.build((entry,))
    session: Dict[str, Any] = {
        "capability_registry": registry,
        "enclave": None,
        "jit_tools": [],
    }
    return session, registry, entry


def _build_fake_sdk(session_id: str, session: Dict[str, Any]) -> MagicMock:
    """Minimal SDK double — only ``kernel.sessions.get`` + ``refresh_schemas``.

    Everything downstream of tool resolution (``ActionExecutor``,
    ``CapabilityRegistry``, the ``static_data_query`` driver) is real
    production code; nothing about *execution* is mocked here.
    """
    sdk = MagicMock(name="FakeSDK")
    sdk.kernel.sessions.get = MagicMock(
        side_effect=lambda sid: session if sid == session_id else None
    )
    sdk.refresh_schemas = AsyncMock(name="refresh_schemas")
    sdk.execute = AsyncMock(
        name="sdk.execute", return_value={"success": True, "trace": "trace-e2e"}
    )
    return sdk


def _assert_no_secrets(payload: Any) -> None:
    blob = json.dumps(payload, sort_keys=True, default=str)
    assert "HYDRA_CANARY_SECRET" not in blob
    assert "Authorization" not in blob
    assert "post_data" not in blob
    assert "token=" not in blob


SESSION_ID = "e2e-session"


# ---------------------------------------------------------------------------
# Anthropic — pure formatter + execute_action bridge
# ---------------------------------------------------------------------------


class TestAnthropicAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.anthropic import AnthropicAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = AnthropicAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]
        assert spec["name"] == entry.descriptor.name
        assert spec["description"] == entry.descriptor.description
        assert spec["input_schema"]["properties"]["path"]["type"] == "string"

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.anthropic import AnthropicAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = AnthropicAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["name"] == "search_products"
        assert result[0]["input_schema"]["properties"]["query"]["type"] == "string"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_execute_action_returns_correct_capability_result(self):
        from hydra_aci.adapters.anthropic import AnthropicAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = AnthropicAdapter(sdk)

        result = await adapter.execute_action(
            SESSION_ID, tool["name"], {"path": "products.0.name"}
        )

        assert result["success"] is True
        assert result["data"] == "Widget"


# ---------------------------------------------------------------------------
# OpenAI — pure formatter + execute_action bridge
# ---------------------------------------------------------------------------


class TestOpenAIAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.openai import OpenAIAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = OpenAIAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]
        assert spec["type"] == "function"
        assert spec["function"]["name"] == entry.descriptor.name
        assert spec["function"]["description"] == entry.descriptor.description
        assert spec["function"]["parameters"]["properties"]["path"]["type"] == "string"

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.openai import OpenAIAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = OpenAIAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["function"]["name"] == "search_products"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_execute_action_returns_correct_capability_result(self):
        from hydra_aci.adapters.openai import OpenAIAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = OpenAIAdapter(sdk)

        result = await adapter.execute_action(
            SESSION_ID, tool["name"], {"path": "products.0.price"}
        )

        assert result["success"] is True
        assert result["data"] == 9.99


# ---------------------------------------------------------------------------
# Gemini — pure formatter (uppercase JSON-Schema types) + execute_action
# ---------------------------------------------------------------------------


class TestGeminiAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.gemini import GeminiAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = GeminiAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]
        assert spec["name"] == entry.descriptor.name
        assert spec["description"] == entry.descriptor.description
        assert spec["parameters"]["type"] == "OBJECT"
        assert spec["parameters"]["properties"]["path"]["type"] == "STRING"

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.gemini import GeminiAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = GeminiAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["name"] == "search_products"
        assert result[0]["parameters"]["properties"]["query"]["type"] == "STRING"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_execute_action_returns_correct_capability_result(self):
        from hydra_aci.adapters.gemini import GeminiAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = GeminiAdapter(sdk)

        result = await adapter.execute_action(
            SESSION_ID, tool["name"], {"path": "products.0.name"}
        )

        assert result["success"] is True
        assert result["data"] == "Widget"


# ---------------------------------------------------------------------------
# Bedrock — pure formatter (toolSpec envelope) + execute_action
# ---------------------------------------------------------------------------


class TestBedrockAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.bedrock import BedrockAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = BedrockAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]["toolSpec"]
        assert spec["name"] == entry.descriptor.name
        assert spec["description"] == entry.descriptor.description
        assert spec["inputSchema"]["json"]["properties"]["path"]["type"] == "string"

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.bedrock import BedrockAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = BedrockAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["toolSpec"]["name"] == "search_products"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_execute_action_returns_correct_capability_result(self):
        from hydra_aci.adapters.bedrock import BedrockAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = BedrockAdapter(sdk)

        result = await adapter.execute_action(
            SESSION_ID, tool["name"], {"path": "products.0.name"}
        )

        assert result["success"] is True
        assert result["data"] == "Widget"


# ---------------------------------------------------------------------------
# AutoGen — OpenAI-shaped formatter + REAL async callables (create_functions)
# ---------------------------------------------------------------------------


class TestAutoGenAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.autogen import AutoGenAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = AutoGenAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]
        assert spec["function"]["name"] == entry.descriptor.name
        assert spec["execution_hint"]["action"] == "static_data_query"
        assert spec["execution_hint"]["source_head"] == "H1"

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.autogen import AutoGenAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = AutoGenAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["function"]["name"] == "search_products"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_create_functions_callable_executes_real_capability(self):
        """create_functions() returns REAL async callables (no execution mocking)."""
        from hydra_aci.adapters.autogen import AutoGenAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = AutoGenAdapter(sdk)

        funcs = adapter.create_functions(SESSION_ID)
        assert len(funcs) == 1
        assert funcs[0].__name__ == tool["name"]

        result = await funcs[0](path="products.0.name")

        assert result["success"] is True
        assert result["data"] == "Widget"


# ---------------------------------------------------------------------------
# CrewAI — dict formatter (always) + REAL CrewAIBaseTool instances (dep-gated)
# ---------------------------------------------------------------------------


class TestCrewAIAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.crewai import CrewAIToolAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = CrewAIToolAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]
        assert spec["name"] == entry.descriptor.name
        assert spec["description"] == entry.descriptor.description
        assert spec["meta"]["hydra"]["capability_id"] == entry.descriptor.capability_id

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.crewai import CrewAIToolAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = CrewAIToolAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["name"] == "search_products"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_execute_action_returns_correct_capability_result(self):
        """execute_action() works regardless of whether crewai is installed."""
        from hydra_aci.adapters.crewai import CrewAIToolAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = CrewAIToolAdapter(sdk)

        result = await adapter.execute_action(
            SESSION_ID, tool["name"], {"path": "products.0.name"}
        )

        assert result["success"] is True
        assert result["data"] == "Widget"

    def test_create_crewai_tools_native_tool_executes_real_capability(self):
        from hydra_aci.adapters.crewai import CREWAI_AVAILABLE, CrewAIToolAdapter

        if not CREWAI_AVAILABLE:
            pytest.skip("crewai is not installed; native CrewAIBaseTool path skipped")

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = CrewAIToolAdapter(sdk)

        crewai_tools = adapter.create_crewai_tools(SESSION_ID)
        assert len(crewai_tools) == 1
        native_tool = crewai_tools[0]
        assert native_tool.name == tool["name"]

        # _run is sync and routes through the real _execute_and_refresh path.
        result_str = native_tool._run(path="products.0.name")
        assert "Widget" in result_str
        assert "'success': True" in result_str


# ---------------------------------------------------------------------------
# LangChain — dict formatter (always) + REAL StructuredTool (dep-gated)
# ---------------------------------------------------------------------------


class TestLangChainAdapterE2E:
    def test_module_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters import langchain_tools

        result = langchain_tools.from_capabilities([_make_capability_dict()])

        assert result[0]["name"] == "search_products"
        _assert_no_secrets(result)

    def test_dynamic_structured_tool_executes_real_capability(self):
        """get_dynamic_tools() returns a REAL StructuredTool bound to sdk.call_tool.

        ``sdk.call_tool`` here is a thin, honest stand-in for
        ``HydraSDK.call_tool`` -> ``HydraOrchestrator.call_tool`` (which pulls
        in kernel/session-lifecycle machinery out of this adapter's scope);
        it forwards straight into the SAME production
        ``BaseAdapter._execute_and_refresh`` -> ``CapabilityRegistry`` ->
        ``ActionExecutor`` path every other adapter in this file exercises
        for real, so the capability execution itself is not mocked.
        """
        pytest.importorskip(
            "langchain_core", reason="langchain-core not installed; skipping"
        )
        from hydra_aci.adapters.base import BaseAdapter
        from hydra_aci.adapters.langchain_tools import get_dynamic_tools

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        real_adapter = BaseAdapter(sdk)

        async def _call_tool(session_id: str, name: str, arguments: Dict[str, Any]):
            return await real_adapter._execute_and_refresh(session_id, name, arguments)

        sdk.call_tool = _call_tool

        tools = get_dynamic_tools(SESSION_ID, sdk)
        assert len(tools) == 1
        structured_tool = tools[0]
        assert structured_tool.name == entry.descriptor.name
        assert structured_tool.description == entry.descriptor.description

        result = structured_tool.func(path="products.0.name")
        assert result["success"] is True
        assert result["data"] == "Widget"


# ---------------------------------------------------------------------------
# MCP — inputSchema formatter + REAL list_tools/call_tool protocol bridge
# ---------------------------------------------------------------------------


class TestMCPAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.mcp import MCPAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = MCPAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]
        assert spec["name"] == entry.descriptor.name
        assert spec["description"] == entry.descriptor.description
        assert spec["inputSchema"]["properties"]["path"]["type"] == "string"
        assert spec["_meta"]["hydra"]["capability_id"] == entry.descriptor.capability_id

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.mcp import MCPAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = MCPAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["name"] == "search_products"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_list_tools_includes_real_descriptor(self):
        from hydra_aci.adapters.mcp import MCPAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = MCPAdapter(sdk)

        listed = await adapter.list_tools(SESSION_ID)

        names = [item["name"] for item in listed]
        assert "hydra_execute" in names
        assert entry.descriptor.name in names

    @pytest.mark.asyncio
    async def test_call_tool_executes_real_capability_over_mcp_envelope(self):
        from hydra_aci.adapters.mcp import MCPAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = MCPAdapter(sdk)

        result = await adapter.call_tool(
            SESSION_ID, tool["name"], {"path": "products.0.name"}
        )

        # MCP's call_tool renders a human-readable summary for generic
        # actions (not the raw payload) — the real data returned by the
        # capability is "Static app data path resolved"; assert on that
        # summary text plus the isError=False envelope, which proves the
        # capability actually executed successfully end-to-end.
        assert result["isError"] is False
        assert "Static app data path resolved" in result["content"][0]["text"]


# ---------------------------------------------------------------------------
# AntiGravity — OpenAI-shaped formatter + hydra_meta + execute_action
# ---------------------------------------------------------------------------


class TestAntiGravityAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.antigravity import AntiGravityAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = AntiGravityAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]
        assert spec["function"]["name"] == entry.descriptor.name
        assert spec["hydra_meta"]["hydra"]["capability_id"] == entry.descriptor.capability_id

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.antigravity import AntiGravityAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = AntiGravityAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["function"]["name"] == "search_products"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_execute_action_returns_correct_capability_result(self):
        from hydra_aci.adapters.antigravity import AntiGravityAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = AntiGravityAdapter(sdk)

        result = await adapter.execute_action(
            SESSION_ID, tool["name"], {"path": "products.0.name"}
        )

        assert result["success"] is True
        assert result["data"] == "Widget"


# ---------------------------------------------------------------------------
# Hermes — Hermes-envelope formatter + execute_action (status/result wrapper)
# ---------------------------------------------------------------------------


class TestHermesAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.hermes import HermesAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = HermesAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]
        assert spec["name"] == entry.descriptor.name
        assert spec["description"] == entry.descriptor.description
        assert spec["input_schema"]["properties"]["path"]["type"] == "string"
        assert spec["metadata"]["action"] == "static_data_query"
        assert spec["metadata"]["hydra"]["source_head"] == "H1"

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.hermes import HermesAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = HermesAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["name"] == "search_products"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_execute_action_returns_correct_capability_result(self):
        from hydra_aci.adapters.hermes import HermesAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = HermesAdapter(sdk)

        result = await adapter.execute_action(
            SESSION_ID, tool["name"], {"path": "products.0.name"}
        )

        assert result["status"] == "success"
        assert result["action"] == "static_data_query"
        assert result["result"]["data"] == "Widget"


# ---------------------------------------------------------------------------
# KimiClaw — OpenAI-shaped formatter + web_context + execute_action wrapper
# ---------------------------------------------------------------------------


class TestKimiClawAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.kimiclaw import KimiClawAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = KimiClawAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]
        assert spec["function"]["name"] == entry.descriptor.name
        assert spec["web_context"]["action_type"] == "static_data_query"
        assert spec["web_context"]["source_head"] == "H1"

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.kimiclaw import KimiClawAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = KimiClawAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["function"]["name"] == "search_products"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_execute_action_returns_correct_capability_result(self):
        from hydra_aci.adapters.kimiclaw import KimiClawAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = KimiClawAdapter(sdk)

        result = await adapter.execute_action(
            SESSION_ID, tool["name"], {"path": "products.0.name"}
        )

        assert result["status"] == "success"
        assert result["action"] == "static_data_query"
        assert result["result"]["data"] == "Widget"
        assert result["web_context"]["action_completed"] is True


# ---------------------------------------------------------------------------
# OpenClaw — OpenAI-shaped formatter + hydra_meta + execute_action
# ---------------------------------------------------------------------------


class TestOpenClawAdapterE2E:
    def test_format_tools_round_trips_real_descriptor(self):
        from hydra_aci.adapters.openclaw import OpenClawAdapter

        tool = _make_static_tool()
        session, _registry, entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = OpenClawAdapter(sdk)

        native = adapter.format_tools(SESSION_ID)

        assert len(native) == 1
        spec = native[0]
        assert spec["function"]["name"] == entry.descriptor.name
        assert spec["hydra_meta"]["hydra"]["capability_id"] == entry.descriptor.capability_id

    def test_from_capabilities_redacts_secrets(self):
        from hydra_aci.adapters.openclaw import OpenClawAdapter

        sdk = _build_fake_sdk(SESSION_ID, {})
        adapter = OpenClawAdapter(sdk)
        result = adapter.from_capabilities([_make_capability_dict()])

        assert result[0]["function"]["name"] == "search_products"
        _assert_no_secrets(result)

    @pytest.mark.asyncio
    async def test_execute_action_returns_correct_capability_result(self):
        from hydra_aci.adapters.openclaw import OpenClawAdapter

        tool = _make_static_tool()
        session, _registry, _entry = _build_real_session(tool)
        sdk = _build_fake_sdk(SESSION_ID, session)
        adapter = OpenClawAdapter(sdk)

        result = await adapter.execute_action(
            SESSION_ID, tool["name"], {"path": "products.0.name"}
        )

        assert result["success"] is True
        assert result["data"] == "Widget"
