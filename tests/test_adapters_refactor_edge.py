"""Edge-case and regression tests for the refactored adapters in Task C3.

Covers:
- MCPAdapter: protocol version is a dated spec version (not "latest")
- HermesAdapter: format_tools emits "name" not "tool_name"
- Each adapter builds a well-formed schema for a sample JIT tool
- Subclassing: each adapter is a subclass of BaseAdapter
- refresh_schemas is called with the canonical single-arg signature after
  DOM-mutating actions in every adapter
"""

from __future__ import annotations

import pytest
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

from hydra_aci.adapters.base import BaseAdapter
from hydra_aci.adapters.mcp import (
    MCPAdapter,
    MCP_PROTOCOL_VERSION,
    MCP_SUPPORTED_PROTOCOL_VERSIONS,
)
from hydra_aci.adapters.hermes import HermesAdapter
from hydra_aci.adapters.kimiclaw import KimiClawAdapter
from hydra_aci.adapters.antigravity import AntiGravityAdapter


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_jit_tool(
    name: str = "click_login",
    action: str = "click",
    *,
    include_params: bool = True,
) -> Dict[str, Any]:
    params: Dict[str, Any] = (
        {"type": "object", "properties": {"value": {"type": "string"}}, "required": []}
        if include_params
        else {}
    )
    tool = {
        "name": name,
        "description": f"Tool {name}",
        "parameters": params,
        "meta": {
            "action": action,
            "role": "interactive",
            "target_name": name,
        },
    }
    if action == "api_call":
        tool["meta"]["url"] = "https://api.example.com/tools"
        tool["meta"]["method"] = "GET"
    return tool


def _make_capability() -> Dict[str, Any]:
    return {
        "id": "cap_search_catalog",
        "name": "catalog.example__search_catalog",
        "namespace": "catalog.example",
        "tool_name": "search_catalog",
        "description": "Search the catalog",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
            },
            "required": ["query"],
        },
        "source_type": "observed_xhr",
        "auth_required": False,
        "side_effect": "read",
        "confidence": 0.89,
        "verifier": {"type": "schema", "checks": ["results"]},
        "fallback_chain": ["browser_probe", "browser_action"],
        "redaction_policy": {"sensitive_input_fields": []},
        "meta": {"source_head": "H3", "source_type": "observed_xhr"},
    }


def _capabilities_from_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Project legacy tool dicts into the canonical capability shape.

    ``BaseAdapter._session_registry`` builds its fallback registry from
    ``session["capabilities"]`` (never ``session["jit_tools"]``), so fixtures
    that hand-author legacy tool dicts must seed capabilities instead.
    """
    return [
        {
            "name": tool.get("name"),
            "tool_name": tool.get("name"),
            "description": tool.get("description"),
            "input_schema": tool.get("parameters"),
            "output_schema": tool.get("output_schema"),
            "confidence": tool.get("confidence"),
            "meta": tool.get("meta"),
        }
        for tool in tools
    ]


def _make_sdk(
    session_id: str = "sess-1",
    tools: List[Dict[str, Any]] | None = None,
    *,
    include_session: bool = True,
) -> MagicMock:
    sdk = MagicMock(name="FakeSDK")
    sdk.refresh_schemas = AsyncMock(name="refresh_schemas")
    if include_session:
        page = MagicMock(name="FakePage")
        page.url = "https://example.com/"
        enclave = MagicMock(name="FakeEnclave")
        enclave.page = page
        session = {
            "enclave": enclave,
            "capabilities": _capabilities_from_tools(tools if tools is not None else []),
            "target": "https://example.com/",
        }
        sdk.kernel.sessions.get = MagicMock(
            side_effect=lambda sid: session if sid == session_id else None
        )
    else:
        sdk.kernel.sessions.get = MagicMock(return_value=None)
    return sdk


# ---------------------------------------------------------------------------
# MCP version string
# ---------------------------------------------------------------------------

class TestMCPProtocolVersion:
    def test_module_constant_is_dated_semver(self):
        """MCP_PROTOCOL_VERSION must be the dated format, never "latest"."""
        assert MCP_PROTOCOL_VERSION != "latest"
        # Dated semver pattern: YYYY-MM-DD
        import re
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", MCP_PROTOCOL_VERSION), (
            f"Expected YYYY-MM-DD format, got {MCP_PROTOCOL_VERSION!r}"
        )

    def test_get_server_capabilities_uses_dated_version(self):
        sdk = _make_sdk()
        adapter = MCPAdapter(sdk)
        caps = adapter.get_server_capabilities()
        # MCP spec shape: top-level "protocolVersion" (not "mcpVersion"),
        # and a nested "serverInfo" object carrying the server name/version.
        assert caps["protocolVersion"] == MCP_PROTOCOL_VERSION
        assert caps["protocolVersion"] != "latest"
        assert caps["serverInfo"]["name"] == "project-hydra-mcp"
        assert "version" in caps["serverInfo"]
        assert caps["capabilities"]["logging"] == {}

    def test_mcp_version_exact_value(self):
        """The version must be the specific agreed protocol date."""
        assert MCP_PROTOCOL_VERSION == "2025-11-25"
        assert "2024-11-05" in MCP_SUPPORTED_PROTOCOL_VERSIONS
        assert "2025-03-26" in MCP_SUPPORTED_PROTOCOL_VERSIONS
        assert "2025-06-18" in MCP_SUPPORTED_PROTOCOL_VERSIONS


@pytest.mark.asyncio
async def test_mcp_adapter_preserves_native_upstream_mcp_result():
    from hydra_aci.runtime.bindings import executable_from_legacy_tool
    from hydra_aci.runtime.registry import CapabilityRegistry

    sdk = _make_sdk("upstream-mcp", [])
    session = sdk.kernel.sessions.get("upstream-mcp")
    entry = executable_from_legacy_tool(
        {
            "name": "mcp_fixture__search",
            "description": "Search through an upstream MCP app",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "mcp_app_call",
                "mcp_app": {"server": "fixture", "tool": "search"},
            },
        },
        namespace="fixture",
        origin="https://example.com",
    )
    session["capability_registry"] = CapabilityRegistry.build((entry,))
    upstream_result = {
        "content": [{"type": "text", "text": "found"}],
        "isError": False,
    }
    sdk._execute_registry_entry = AsyncMock(return_value=upstream_result)
    adapter = MCPAdapter(sdk)

    result = await adapter.call_tool(
        "upstream-mcp",
        "mcp_fixture__search",
        {"query": "hydra"},
    )

    assert result == upstream_result


# ---------------------------------------------------------------------------
# BaseAdapter subclassing
# ---------------------------------------------------------------------------

class TestAdaptersSubclassBaseAdapter:
    def test_mcp_is_base_adapter_subclass(self):
        assert issubclass(MCPAdapter, BaseAdapter)

    def test_hermes_is_base_adapter_subclass(self):
        assert issubclass(HermesAdapter, BaseAdapter)

    def test_kimiclaw_is_base_adapter_subclass(self):
        assert issubclass(KimiClawAdapter, BaseAdapter)

    def test_antigravity_is_base_adapter_subclass(self):
        assert issubclass(AntiGravityAdapter, BaseAdapter)

    def test_mcp_init_sets_sdk_and_executor(self):
        sdk = _make_sdk()
        adapter = MCPAdapter(sdk)
        assert adapter.sdk is sdk
        assert adapter.executor is not None

    def test_hermes_init_sets_sdk_and_executor(self):
        sdk = _make_sdk()
        adapter = HermesAdapter(sdk)
        assert adapter.sdk is sdk
        assert adapter.executor is not None

    def test_kimiclaw_init_sets_sdk_and_executor(self):
        sdk = _make_sdk()
        adapter = KimiClawAdapter(sdk)
        assert adapter.sdk is sdk
        assert adapter.executor is not None

    def test_antigravity_init_sets_sdk_and_executor(self):
        sdk = _make_sdk()
        adapter = AntiGravityAdapter(sdk)
        assert adapter.sdk is sdk
        assert adapter.executor is not None


# ---------------------------------------------------------------------------
# Hermes: "name" key (not "tool_name")
# ---------------------------------------------------------------------------

class TestHermesFormatToolsNameKey:
    def test_format_tools_emits_name_not_tool_name(self):
        tool = _make_jit_tool("submit_form", action="click")
        sdk = _make_sdk(tools=[tool])
        adapter = HermesAdapter(sdk)

        result = adapter.format_tools("sess-1")

        assert len(result) == 1
        entry = result[0]
        assert "name" in entry, "Expected 'name' key in Hermes tool entry"
        assert "tool_name" not in entry, "Unexpected legacy 'tool_name' key in Hermes tool entry"
        assert entry["name"] == "submit_form"

    def test_format_tools_name_matches_jit_tool_name(self):
        tools = [
            _make_jit_tool("click_a", action="click"),
            _make_jit_tool("type_b", action="type"),
        ]
        sdk = _make_sdk(tools=tools)
        adapter = HermesAdapter(sdk)

        result = adapter.format_tools("sess-1")

        names = [t["name"] for t in result]
        assert names == ["click_a", "type_b"]

    def test_format_static_tool_also_uses_name(self):
        sdk = _make_sdk()
        adapter = HermesAdapter(sdk)
        static = adapter.format_static_tool()
        assert static["name"] == "hydra_execute"
        assert "tool_name" not in static


# ---------------------------------------------------------------------------
# MCP: format_tools / list_tools schema shape
# ---------------------------------------------------------------------------

class TestMCPFormatTools:
    def test_format_tools_returns_inputschema_not_parameters(self):
        tool = _make_jit_tool("do_thing", action="click")
        sdk = _make_sdk(tools=[tool])
        adapter = MCPAdapter(sdk)

        result = adapter.format_tools("sess-1")

        assert len(result) == 1
        entry = result[0]
        assert "inputSchema" in entry
        assert "parameters" not in entry
        assert entry["name"] == "do_thing"

    def test_format_tools_normalizes_empty_parameters(self):
        """A JIT tool with missing parameters dict still produces valid inputSchema."""
        tool = _make_jit_tool("bare_tool", include_params=False)
        sdk = _make_sdk(tools=[tool])
        adapter = MCPAdapter(sdk)

        result = adapter.format_tools("sess-1")

        schema = result[0]["inputSchema"]
        assert schema["type"] == "object"
        assert "properties" in schema
        assert "required" in schema

    @pytest.mark.asyncio
    async def test_list_tools_includes_static_and_jit(self):
        tool = _make_jit_tool("jit_click")
        sdk = _make_sdk(tools=[tool])
        adapter = MCPAdapter(sdk)

        tools = await adapter.list_tools("sess-1")

        names = [t["name"] for t in tools]
        assert "hydra_execute" in names
        assert "jit_click" in names

    @pytest.mark.asyncio
    async def test_list_tools_returns_only_static_when_no_jit(self):
        sdk = _make_sdk(tools=[])
        adapter = MCPAdapter(sdk)

        tools = await adapter.list_tools("sess-1")

        assert len(tools) == 1
        assert tools[0]["name"] == "hydra_execute"

    def test_from_capabilities_preserves_mcp_meta(self):
        sdk = _make_sdk(tools=[])
        adapter = MCPAdapter(sdk)

        result = adapter.from_capabilities([_make_capability()])

        assert result[0]["name"] == "search_catalog"
        assert result[0]["inputSchema"]["required"] == ["query"]
        assert result[0]["_meta"]["hydra"]["source_head"] == "H3"
        assert result[0]["_meta"]["hydra"]["source_type"] == "observed_xhr"


# ---------------------------------------------------------------------------
# Hermes: schema shape for a sample tool
# ---------------------------------------------------------------------------

class TestHermesSchemaShape:
    def test_format_tools_schema_has_required_keys(self):
        tool = _make_jit_tool("fill_input", action="type")
        sdk = _make_sdk(tools=[tool])
        adapter = HermesAdapter(sdk)

        result = adapter.format_tools("sess-1")

        entry = result[0]
        assert "name" in entry
        assert "description" in entry
        assert "input_schema" in entry
        assert "metadata" in entry

    def test_format_tools_normalizes_bare_parameters(self):
        tool = _make_jit_tool("bare_tool", include_params=False)
        sdk = _make_sdk(tools=[tool])
        adapter = HermesAdapter(sdk)

        result = adapter.format_tools("sess-1")

        schema = result[0]["input_schema"]
        assert schema["type"] == "object"
        assert "properties" in schema
        assert "required" in schema

    def test_metadata_block_contains_action(self):
        tool = _make_jit_tool("type_field", action="type")
        sdk = _make_sdk(tools=[tool])
        adapter = HermesAdapter(sdk)

        result = adapter.format_tools("sess-1")

        assert result[0]["metadata"]["action"] == "type"

    def test_from_capabilities_preserves_hydra_metadata(self):
        sdk = _make_sdk(tools=[])
        adapter = HermesAdapter(sdk)

        result = adapter.from_capabilities([_make_capability()])

        assert result[0]["name"] == "search_catalog"
        assert result[0]["metadata"]["hydra"]["capability_id"] == "cap_search_catalog"
        assert result[0]["metadata"]["hydra"]["source_type"] == "observed_xhr"


# ---------------------------------------------------------------------------
# KimiClaw: schema shape + web_context extension
# ---------------------------------------------------------------------------

class TestKimiClawSchemaShape:
    def test_format_tools_has_type_function_and_web_context(self):
        tool = _make_jit_tool("scroll_down", action="scroll")
        sdk = _make_sdk(tools=[tool])
        adapter = KimiClawAdapter(sdk)

        result = adapter.format_tools("sess-1")

        entry = result[0]
        assert entry["type"] == "function"
        assert "web_context" in entry
        assert entry["function"]["name"] == "scroll_down"

    def test_format_tools_normalizes_bare_parameters(self):
        tool = _make_jit_tool("bare_tool", include_params=False)
        sdk = _make_sdk(tools=[tool])
        adapter = KimiClawAdapter(sdk)

        result = adapter.format_tools("sess-1")

        params = result[0]["function"]["parameters"]
        assert params["type"] == "object"
        assert "properties" in params
        assert "required" in params

    def test_web_context_mutates_dom_true_for_click(self):
        tool = _make_jit_tool("click_btn", action="click")
        sdk = _make_sdk(tools=[tool])
        adapter = KimiClawAdapter(sdk)

        result = adapter.format_tools("sess-1")

        assert result[0]["web_context"]["mutates_dom"] is True

    def test_web_context_mutates_dom_false_for_extract(self):
        tool = _make_jit_tool("get_text", action="extract_content")
        sdk = _make_sdk(tools=[tool])
        adapter = KimiClawAdapter(sdk)

        result = adapter.format_tools("sess-1")

        assert result[0]["web_context"]["mutates_dom"] is False

    def test_static_tool_has_web_context(self):
        sdk = _make_sdk()
        adapter = KimiClawAdapter(sdk)
        static = adapter.format_static_tool()
        assert "web_context" in static
        assert static["function"]["name"] == "hydra_execute"

    def test_from_capabilities_preserves_web_context_metadata(self):
        sdk = _make_sdk(tools=[])
        adapter = KimiClawAdapter(sdk)

        result = adapter.from_capabilities([_make_capability()])

        assert result[0]["function"]["name"] == "search_catalog"
        assert result[0]["web_context"]["source_head"] == "H3"
        assert result[0]["web_context"]["source_type"] == "observed_xhr"
        assert result[0]["web_context"]["capability_id"] == "cap_search_catalog"


# ---------------------------------------------------------------------------
# AntiGravity: schema shape + hydra_meta extension
# ---------------------------------------------------------------------------

class TestAntiGravitySchemaShape:
    def test_format_tools_has_type_function_and_hydra_meta(self):
        tool = _make_jit_tool("api_fetch", action="api_call")
        sdk = _make_sdk(tools=[tool])
        adapter = AntiGravityAdapter(sdk)

        result = adapter.format_tools("sess-1")

        entry = result[0]
        assert entry["type"] == "function"
        assert "hydra_meta" in entry
        assert entry["function"]["name"] == "api_fetch"

    def test_format_tools_normalizes_bare_parameters(self):
        tool = _make_jit_tool("bare_tool", include_params=False)
        sdk = _make_sdk(tools=[tool])
        adapter = AntiGravityAdapter(sdk)

        result = adapter.format_tools("sess-1")

        params = result[0]["function"]["parameters"]
        assert params["type"] == "object"
        assert "properties" in params
        assert "required" in params

    def test_hydra_meta_contains_action(self):
        tool = _make_jit_tool("id_click_btn", action="id_click")
        sdk = _make_sdk(tools=[tool])
        adapter = AntiGravityAdapter(sdk)

        result = adapter.format_tools("sess-1")

        assert result[0]["hydra_meta"]["action"] == "id_click"

    def test_static_tool_no_hydra_meta_extension(self):
        """Static tool is plain OpenAI-compat, no hydra_meta required."""
        sdk = _make_sdk()
        adapter = AntiGravityAdapter(sdk)
        static = adapter.format_static_tool()
        assert static["type"] == "function"
        assert static["function"]["name"] == "hydra_execute"

    def test_from_capabilities_preserves_hydra_meta(self):
        sdk = _make_sdk(tools=[])
        adapter = AntiGravityAdapter(sdk)

        result = adapter.from_capabilities([_make_capability()])

        assert result[0]["function"]["name"] == "search_catalog"
        assert result[0]["hydra_meta"]["hydra"]["source_head"] == "H3"
        assert result[0]["hydra_meta"]["hydra"]["source_type"] == "observed_xhr"


class TestOpenClawSchemaShape:
    def test_openclaw_adapter_imports_and_formats_capabilities(self):
        from hydra_aci.adapters.openclaw import OpenClawAdapter

        sdk = _make_sdk(tools=[])
        adapter = OpenClawAdapter(sdk)

        result = adapter.from_capabilities([_make_capability()])

        assert result[0]["type"] == "function"
        assert result[0]["function"]["name"] == "search_catalog"
        assert result[0]["function"]["parameters"]["required"] == ["query"]
        assert result[0]["hydra_meta"]["hydra"]["source_type"] == "observed_xhr"


# ---------------------------------------------------------------------------
# refresh_schemas called with single arg (canonical signature)
# ---------------------------------------------------------------------------

class TestRefreshSchemasArity:
    """All adapters must call refresh_schemas(session_id) — no extra args."""

    def _stub_executor(self, adapter: Any, success: bool = True) -> None:
        adapter.executor = MagicMock(name="FakeExecutor")
        adapter.executor.execute = AsyncMock(return_value={"success": success})

    @pytest.mark.asyncio
    async def test_hermes_execute_action_refresh_single_arg(self):
        tool = _make_jit_tool("click_ok", action="click")
        sdk = _make_sdk(tools=[tool])
        adapter = HermesAdapter(sdk)
        self._stub_executor(adapter)

        await adapter.execute_action("sess-1", "click_ok", {})

        sdk.refresh_schemas.assert_awaited_once_with("sess-1")

    @pytest.mark.asyncio
    async def test_kimiclaw_execute_action_refresh_single_arg(self):
        tool = _make_jit_tool("type_field", action="type")
        sdk = _make_sdk(tools=[tool])
        adapter = KimiClawAdapter(sdk)
        self._stub_executor(adapter)

        await adapter.execute_action("sess-1", "type_field", {})

        sdk.refresh_schemas.assert_awaited_once_with("sess-1")

    @pytest.mark.asyncio
    async def test_antigravity_execute_action_refresh_single_arg(self):
        tool = _make_jit_tool("id_click_x", action="id_click")
        sdk = _make_sdk(tools=[tool])
        adapter = AntiGravityAdapter(sdk)
        self._stub_executor(adapter)

        await adapter.execute_action("sess-1", "id_click_x", {})

        sdk.refresh_schemas.assert_awaited_once_with("sess-1")

    @pytest.mark.asyncio
    async def test_mcp_call_tool_refresh_single_arg(self):
        tool = _make_jit_tool("click_btn", action="click")
        sdk = _make_sdk(tools=[tool])
        adapter = MCPAdapter(sdk)
        self._stub_executor(adapter)

        await adapter.call_tool("sess-1", "click_btn", {})

        sdk.refresh_schemas.assert_awaited_once_with("sess-1")


# ---------------------------------------------------------------------------
# Canonical error shape preserved for non-protocol paths
# ---------------------------------------------------------------------------

class TestCanonicalErrorShape:
    @pytest.mark.asyncio
    async def test_antigravity_returns_canonical_error_for_missing_session(self):
        sdk = _make_sdk(include_session=False)
        adapter = AntiGravityAdapter(sdk)

        result = await adapter.execute_action("ghost", "any_tool", {})

        assert result.get("success") is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_antigravity_returns_canonical_error_for_missing_tool(self):
        sdk = _make_sdk(tools=[_make_jit_tool("real_tool")])
        adapter = AntiGravityAdapter(sdk)

        result = await adapter.execute_action("sess-1", "nonexistent", {})

        assert result.get("success") is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_mcp_returns_iserror_true_for_missing_session(self):
        sdk = _make_sdk(include_session=False)
        adapter = MCPAdapter(sdk)

        result = await adapter.call_tool("ghost", "any_tool", {})

        assert result.get("isError") is True
        assert result.get("content") is not None
