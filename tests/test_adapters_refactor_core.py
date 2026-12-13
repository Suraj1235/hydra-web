"""Tests verifying that the four core adapters (OpenAI, Anthropic, Gemini, Bedrock)
correctly subclass BaseAdapter, emit their expected framework-specific schema
shapes, and return canonical error responses for unknown session/tool.

No real browser or network traffic is used — all SDK/executor interactions are
stubbed out with lightweight fakes.
"""

from __future__ import annotations

import pytest
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

from hydra_aci.adapters.base import BaseAdapter
from hydra_aci.adapters.openai import OpenAIAdapter
from hydra_aci.adapters.anthropic import AnthropicAdapter
from hydra_aci.adapters.gemini import GeminiAdapter
from hydra_aci.adapters.bedrock import BedrockAdapter


# ---------------------------------------------------------------------------
# Shared fake helpers (mirrored from test_adapter_base.py convention)
# ---------------------------------------------------------------------------

def _make_fake_page() -> MagicMock:
    return MagicMock(name="FakePage")


def _make_fake_enclave(page: Any) -> MagicMock:
    enclave = MagicMock(name="FakeEnclave")
    enclave.page = page
    return enclave


def _make_tool(
    name: str = "click_button",
    description: str = "Click a button",
    action: str = "click",
    properties: Dict[str, Any] | None = None,
    required: List[str] | None = None,
) -> Dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties or {"selector": {"type": "string", "description": "CSS selector"}},
            "required": required or ["selector"],
        },
        "meta": {"action": action},
    }


def _make_capability() -> Dict[str, Any]:
    return {
        "id": "cap_orders_list",
        "name": "shop.example__list_orders",
        "namespace": "shop.example",
        "tool_name": "list_orders",
        "description": "List customer orders",
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Order status"},
            },
            "required": ["status"],
        },
        "source_type": "openapi",
        "auth_required": False,
        "side_effect": "read",
        "confidence": 0.95,
        "verifier": {"type": "schema", "checks": ["status"]},
        "fallback_chain": ["observed_xhr", "browser_action"],
        "redaction_policy": {"sensitive_input_fields": []},
        "meta": {"source_head": "H1", "source_type": "openapi"},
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


def _make_fake_sdk(
    session_id: str = "sess-1",
    tools: List[Dict[str, Any]] | None = None,
    *,
    include_session: bool = True,
) -> MagicMock:
    sdk = MagicMock(name="FakeSDK")
    sdk.refresh_schemas = AsyncMock(name="refresh_schemas")

    if include_session:
        page = _make_fake_page()
        enclave = _make_fake_enclave(page)
        session = {
            "enclave": enclave,
            "capabilities": _capabilities_from_tools(tools if tools is not None else []),
        }
        sdk.kernel.sessions.get = MagicMock(
            side_effect=lambda sid: session if sid == session_id else None
        )
    else:
        sdk.kernel.sessions.get = MagicMock(return_value=None)

    return sdk


def _stub_executor(adapter: Any, result: Dict[str, Any]) -> MagicMock:
    """Replace adapter.executor with a stub returning *result*."""
    stub = MagicMock(name="FakeExecutor")
    stub.execute = AsyncMock(return_value=result)
    adapter.executor = stub
    return stub


# ===========================================================================
# Subclass verification
# ===========================================================================

class TestSubclassesBaseAdapter:
    def test_openai_is_base_adapter(self):
        assert issubclass(OpenAIAdapter, BaseAdapter)

    def test_anthropic_is_base_adapter(self):
        assert issubclass(AnthropicAdapter, BaseAdapter)

    def test_gemini_is_base_adapter(self):
        assert issubclass(GeminiAdapter, BaseAdapter)

    def test_bedrock_is_base_adapter(self):
        assert issubclass(BedrockAdapter, BaseAdapter)

    def test_openai_init_sets_sdk_and_executor(self):
        sdk = _make_fake_sdk()
        adapter = OpenAIAdapter(sdk)
        assert adapter.sdk is sdk
        assert adapter.executor is not None

    def test_anthropic_init_sets_sdk_and_executor(self):
        sdk = _make_fake_sdk()
        adapter = AnthropicAdapter(sdk)
        assert adapter.sdk is sdk
        assert adapter.executor is not None

    def test_gemini_init_sets_sdk_and_executor(self):
        sdk = _make_fake_sdk()
        adapter = GeminiAdapter(sdk)
        assert adapter.sdk is sdk
        assert adapter.executor is not None

    def test_bedrock_init_sets_sdk_and_executor(self):
        sdk = _make_fake_sdk()
        adapter = BedrockAdapter(sdk)
        assert adapter.sdk is sdk
        assert adapter.executor is not None


# ===========================================================================
# OpenAI adapter schema shape
# ===========================================================================

class TestOpenAISchemaShape:
    def _make(self, tools=None):
        default = [_make_tool()] if tools is None else tools
        sdk = _make_fake_sdk("s1", default)
        return OpenAIAdapter(sdk)

    def test_format_tools_returns_openai_envelope(self):
        adapter = self._make()
        result = adapter.format_tools("s1")

        assert len(result) == 1
        entry = result[0]
        assert entry["type"] == "function"
        assert "function" in entry
        fn = entry["function"]
        assert fn["name"] == "click_button"
        assert fn["description"] == "Click a button"
        assert "parameters" in fn

    def test_format_tools_parameters_has_required_fields(self):
        adapter = self._make()
        result = adapter.format_tools("s1")
        params = result[0]["function"]["parameters"]

        assert params["type"] == "object"
        assert "properties" in params
        assert "required" in params

    def test_format_tools_empty_session_returns_empty(self):
        adapter = self._make([])
        result = adapter.format_tools("s1")
        assert result == []

    def test_format_tools_missing_session_returns_empty(self):
        sdk = _make_fake_sdk(include_session=False)
        adapter = OpenAIAdapter(sdk)
        result = adapter.format_tools("nonexistent")
        assert result == []

    def test_format_static_tool_openai_shape(self):
        adapter = self._make()
        result = adapter.format_static_tool()

        assert result["type"] == "function"
        fn = result["function"]
        assert fn["name"] == "hydra_execute"
        assert isinstance(fn["description"], str)
        assert len(fn["description"]) > 10
        params = fn["parameters"]
        assert "target" in params["properties"]
        assert "goal" in params["properties"]
        assert "target" in params["required"]
        assert "goal" in params["required"]

    def test_format_static_tool_uses_hydra_execute_description(self):
        sdk = _make_fake_sdk()
        adapter = OpenAIAdapter(sdk)
        result = adapter.format_static_tool()
        assert result["function"]["description"] == BaseAdapter.HYDRA_EXECUTE_DESCRIPTION

    def test_format_tools_fills_missing_parameters(self):
        """A tool with no 'parameters' key should still produce valid schema."""
        tool = {
            "name": "bare_tool",
            "description": "No params",
            "meta": {"action": "click"},
            # no "parameters" key
        }
        sdk = _make_fake_sdk("s1", [tool])
        adapter = OpenAIAdapter(sdk)
        result = adapter.format_tools("s1")
        params = result[0]["function"]["parameters"]
        assert params["type"] == "object"
        assert params["properties"] == {}
        assert params["required"] == []

    def test_from_capabilities_formats_canonical_capability(self):
        adapter = self._make([])

        result = adapter.from_capabilities([_make_capability()])

        fn = result[0]["function"]
        assert fn["name"] == "list_orders"
        assert fn["description"] == "List customer orders"
        assert fn["parameters"]["properties"]["status"]["type"] == "string"


# ===========================================================================
# Anthropic adapter schema shape
# ===========================================================================

class TestAnthropicSchemaShape:
    def _make(self, tools=None):
        default = [_make_tool()] if tools is None else tools
        sdk = _make_fake_sdk("s1", default)
        return AnthropicAdapter(sdk)

    def test_format_tools_returns_anthropic_envelope(self):
        adapter = self._make()
        result = adapter.format_tools("s1")

        assert len(result) == 1
        entry = result[0]
        assert entry["name"] == "click_button"
        assert entry["description"] == "Click a button"
        assert "input_schema" in entry
        # Anthropic has NO wrapping "type"/"function" key
        assert "type" not in entry
        assert "function" not in entry

    def test_format_tools_input_schema_has_required_fields(self):
        adapter = self._make()
        result = adapter.format_tools("s1")
        schema = result[0]["input_schema"]

        assert schema["type"] == "object"
        assert "properties" in schema
        assert "required" in schema

    def test_format_tools_empty_session_returns_empty(self):
        adapter = self._make([])
        assert adapter.format_tools("s1") == []

    def test_format_static_tool_anthropic_shape(self):
        adapter = self._make()
        result = adapter.format_static_tool()

        assert result["name"] == "hydra_execute"
        assert isinstance(result["description"], str)
        assert "input_schema" in result
        schema = result["input_schema"]
        assert "target" in schema["properties"]
        assert "goal" in schema["properties"]
        assert "target" in schema["required"]
        assert "goal" in schema["required"]

    def test_format_static_tool_uses_hydra_execute_description(self):
        sdk = _make_fake_sdk()
        adapter = AnthropicAdapter(sdk)
        result = adapter.format_static_tool()
        assert result["description"] == BaseAdapter.HYDRA_EXECUTE_DESCRIPTION

    def test_format_tools_fills_missing_parameters(self):
        tool = {
            "name": "bare_tool",
            "description": "No params",
            "meta": {"action": "click"},
        }
        sdk = _make_fake_sdk("s1", [tool])
        adapter = AnthropicAdapter(sdk)
        result = adapter.format_tools("s1")
        schema = result[0]["input_schema"]
        assert schema["type"] == "object"
        assert schema["properties"] == {}
        assert schema["required"] == []

    def test_from_capabilities_formats_canonical_capability(self):
        adapter = self._make([])

        result = adapter.from_capabilities([_make_capability()])

        assert result[0]["name"] == "list_orders"
        assert result[0]["description"] == "List customer orders"
        assert result[0]["input_schema"]["required"] == ["status"]


# ===========================================================================
# Gemini adapter schema shape
# ===========================================================================

class TestGeminiSchemaShape:
    def _make(self, tools=None):
        default = [_make_tool()] if tools is None else tools
        sdk = _make_fake_sdk("s1", default)
        return GeminiAdapter(sdk)

    def test_format_tools_returns_gemini_envelope(self):
        adapter = self._make()
        result = adapter.format_tools("s1")

        assert len(result) == 1
        entry = result[0]
        assert entry["name"] == "click_button"
        assert entry["description"] == "Click a button"
        assert "parameters" in entry
        # No "type"/"function" wrapping
        assert "type" not in entry
        assert "function" not in entry

    def test_format_tools_uppercase_object_type(self):
        adapter = self._make()
        result = adapter.format_tools("s1")
        params = result[0]["parameters"]
        assert params["type"] == "OBJECT"

    def test_format_tools_property_types_are_uppercase(self):
        tool = _make_tool(
            properties={"label": {"type": "string", "description": "A label"}},
            required=["label"],
        )
        sdk = _make_fake_sdk("s1", [tool])
        adapter = GeminiAdapter(sdk)
        result = adapter.format_tools("s1")
        props = result[0]["parameters"]["properties"]
        assert props["label"]["type"] == "STRING"

    def test_format_tools_empty_session_returns_empty(self):
        adapter = self._make([])
        assert adapter.format_tools("s1") == []

    def test_format_static_tool_gemini_shape(self):
        adapter = self._make()
        result = adapter.format_static_tool()

        assert result["name"] == "hydra_execute"
        assert "parameters" in result
        params = result["parameters"]
        assert params["type"] == "OBJECT"
        assert params["properties"]["target"]["type"] == "STRING"
        assert params["properties"]["goal"]["type"] == "STRING"
        assert "target" in params["required"]
        assert "goal" in params["required"]

    def test_format_static_tool_uses_hydra_execute_description(self):
        sdk = _make_fake_sdk()
        adapter = GeminiAdapter(sdk)
        result = adapter.format_static_tool()
        assert result["description"] == BaseAdapter.HYDRA_EXECUTE_DESCRIPTION

    def test_convert_properties_all_types(self):
        sdk = _make_fake_sdk()
        adapter = GeminiAdapter(sdk)
        props = {
            "a": {"type": "string"},
            "b": {"type": "integer"},
            "c": {"type": "number"},
            "d": {"type": "boolean"},
        }
        result = adapter._convert_properties(props)
        assert result["a"]["type"] == "STRING"
        assert result["b"]["type"] == "INTEGER"
        assert result["c"]["type"] == "NUMBER"
        assert result["d"]["type"] == "BOOLEAN"

    def test_convert_properties_array_with_items(self):
        sdk = _make_fake_sdk()
        adapter = GeminiAdapter(sdk)
        props = {
            "tags": {"type": "array", "items": {"type": "string"}, "description": "Tags"},
        }
        result = adapter._convert_properties(props)
        assert result["tags"]["type"] == "ARRAY"
        assert result["tags"]["items"]["type"] == "STRING"

    def test_convert_properties_nested_object(self):
        sdk = _make_fake_sdk()
        adapter = GeminiAdapter(sdk)
        props = {
            "config": {
                "type": "object",
                "description": "Config",
                "properties": {
                    "key": {"type": "string", "description": "A key"},
                }
            }
        }
        result = adapter._convert_properties(props)
        assert result["config"]["type"] == "OBJECT"
        assert result["config"]["properties"]["key"]["type"] == "STRING"

    def test_from_capabilities_formats_canonical_capability(self):
        adapter = self._make([])

        result = adapter.from_capabilities([_make_capability()])

        assert result[0]["name"] == "list_orders"
        assert result[0]["parameters"]["type"] == "OBJECT"
        assert result[0]["parameters"]["properties"]["status"]["type"] == "STRING"


# ===========================================================================
# Bedrock adapter schema shape
# ===========================================================================

class TestBedrockSchemaShape:
    def _make(self, tools=None):
        default = [_make_tool()] if tools is None else tools
        sdk = _make_fake_sdk("s1", default)
        return BedrockAdapter(sdk)

    def test_format_tools_returns_bedrock_envelope(self):
        adapter = self._make()
        result = adapter.format_tools("s1")

        assert len(result) == 1
        entry = result[0]
        assert "toolSpec" in entry
        spec = entry["toolSpec"]
        assert spec["name"] == "click_button"
        assert spec["description"] == "Click a button"
        assert "inputSchema" in spec
        assert "json" in spec["inputSchema"]

    def test_format_tools_input_schema_json_has_required_fields(self):
        adapter = self._make()
        result = adapter.format_tools("s1")
        schema = result[0]["toolSpec"]["inputSchema"]["json"]

        assert schema["type"] == "object"
        assert "properties" in schema
        assert "required" in schema

    def test_format_tools_empty_session_returns_empty(self):
        adapter = self._make([])
        assert adapter.format_tools("s1") == []

    def test_format_static_tool_bedrock_shape(self):
        adapter = self._make()
        result = adapter.format_static_tool()

        assert "toolSpec" in result
        spec = result["toolSpec"]
        assert spec["name"] == "hydra_execute"
        assert isinstance(spec["description"], str)
        schema_json = spec["inputSchema"]["json"]
        assert "target" in schema_json["properties"]
        assert "goal" in schema_json["properties"]
        assert "target" in schema_json["required"]
        assert "goal" in schema_json["required"]

    def test_format_static_tool_uses_hydra_execute_description(self):
        sdk = _make_fake_sdk()
        adapter = BedrockAdapter(sdk)
        result = adapter.format_static_tool()
        assert result["toolSpec"]["description"] == BaseAdapter.HYDRA_EXECUTE_DESCRIPTION

    def test_format_tools_fills_missing_parameters(self):
        tool = {
            "name": "bare_tool",
            "description": "No params",
            "meta": {"action": "click"},
        }
        sdk = _make_fake_sdk("s1", [tool])
        adapter = BedrockAdapter(sdk)
        result = adapter.format_tools("s1")
        schema = result[0]["toolSpec"]["inputSchema"]["json"]
        assert schema["type"] == "object"
        assert schema["properties"] == {}
        assert schema["required"] == []

    def test_from_capabilities_formats_canonical_capability(self):
        adapter = self._make([])

        result = adapter.from_capabilities([_make_capability()])

        spec = result[0]["toolSpec"]
        assert spec["name"] == "list_orders"
        assert spec["description"] == "List customer orders"
        assert spec["inputSchema"]["json"]["required"] == ["status"]


# ===========================================================================
# execute_action — canonical error for unknown session/tool
# ===========================================================================

class TestExecuteActionCanonicalErrors:
    """Each adapter must return {"success": False, "error": ...} when the
    session or tool cannot be resolved."""

    @pytest.mark.asyncio
    async def test_openai_missing_session_returns_canonical_error(self):
        sdk = _make_fake_sdk(include_session=False)
        adapter = OpenAIAdapter(sdk)
        result = await adapter.execute_action("ghost_session", "any_tool", {})
        assert result["success"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_openai_missing_tool_returns_canonical_error(self):
        sdk = _make_fake_sdk("s1", [_make_tool("real_tool")])
        adapter = OpenAIAdapter(sdk)
        result = await adapter.execute_action("s1", "missing_tool", {})
        assert result["success"] is False
        assert "missing_tool" in result["error"]

    @pytest.mark.asyncio
    async def test_anthropic_missing_session_returns_canonical_error(self):
        sdk = _make_fake_sdk(include_session=False)
        adapter = AnthropicAdapter(sdk)
        result = await adapter.execute_action("ghost_session", "any_tool", {})
        assert result["success"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_anthropic_missing_tool_returns_canonical_error(self):
        sdk = _make_fake_sdk("s1", [_make_tool("real_tool")])
        adapter = AnthropicAdapter(sdk)
        result = await adapter.execute_action("s1", "missing_tool", {})
        assert result["success"] is False
        assert "missing_tool" in result["error"]

    @pytest.mark.asyncio
    async def test_gemini_missing_session_returns_canonical_error(self):
        sdk = _make_fake_sdk(include_session=False)
        adapter = GeminiAdapter(sdk)
        result = await adapter.execute_action("ghost_session", "any_tool", {})
        assert result["success"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_gemini_missing_tool_returns_canonical_error(self):
        sdk = _make_fake_sdk("s1", [_make_tool("real_tool")])
        adapter = GeminiAdapter(sdk)
        result = await adapter.execute_action("s1", "missing_tool", {})
        assert result["success"] is False
        assert "missing_tool" in result["error"]

    @pytest.mark.asyncio
    async def test_bedrock_missing_session_returns_canonical_error(self):
        sdk = _make_fake_sdk(include_session=False)
        adapter = BedrockAdapter(sdk)
        result = await adapter.execute_action("ghost_session", "any_tool", {})
        assert result["success"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_bedrock_missing_tool_returns_canonical_error(self):
        sdk = _make_fake_sdk("s1", [_make_tool("real_tool")])
        adapter = BedrockAdapter(sdk)
        result = await adapter.execute_action("s1", "missing_tool", {})
        assert result["success"] is False
        assert "missing_tool" in result["error"]


# ===========================================================================
# execute_action — successful dispatch delegates to _execute_and_refresh
# ===========================================================================

class TestExecuteActionDelegation:
    """Verify execute_action routes to _execute_and_refresh (not a re-impl)
    and that refresh_schemas is called on mutating actions."""

    @pytest.mark.asyncio
    async def test_openai_execute_calls_refresh_on_click(self):
        tool = _make_tool("btn", action="click")
        sdk = _make_fake_sdk("s1", [tool])
        adapter = OpenAIAdapter(sdk)
        _stub_executor(adapter, {"success": True})

        result = await adapter.execute_action("s1", "btn", {})
        assert result["success"] is True
        sdk.refresh_schemas.assert_awaited_once_with("s1")

    @pytest.mark.asyncio
    async def test_anthropic_execute_calls_refresh_on_type(self):
        tool = _make_tool("inp", action="type")
        sdk = _make_fake_sdk("s1", [tool])
        adapter = AnthropicAdapter(sdk)
        _stub_executor(adapter, {"success": True})

        result = await adapter.execute_action("s1", "inp", {"value": "hello"})
        assert result["success"] is True
        sdk.refresh_schemas.assert_awaited_once_with("s1")

    @pytest.mark.asyncio
    async def test_gemini_execute_no_refresh_on_extract(self):
        tool = _make_tool("scrape", action="extract")
        sdk = _make_fake_sdk("s1", [tool])
        adapter = GeminiAdapter(sdk)
        _stub_executor(adapter, {"success": True, "data": "x"})

        result = await adapter.execute_action("s1", "scrape", {})
        assert result["success"] is True
        sdk.refresh_schemas.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_bedrock_execute_calls_refresh_on_id_click(self):
        tool = _make_tool("btn_id", action="id_click")
        sdk = _make_fake_sdk("s1", [tool])
        adapter = BedrockAdapter(sdk)
        _stub_executor(adapter, {"success": True})

        result = await adapter.execute_action("s1", "btn_id", {})
        assert result["success"] is True
        sdk.refresh_schemas.assert_awaited_once_with("s1")


# ===========================================================================
# refresh_schemas is called with single positional arg (not two args)
# ===========================================================================

class TestRefreshSchemasArity:
    """The old code called refresh_schemas(session_id, None) — the refactor
    must use refresh_schemas(session_id) (single positional, no None)."""

    @pytest.mark.asyncio
    async def test_openai_refresh_single_arg(self):
        tool = _make_tool("btn", action="click")
        sdk = _make_fake_sdk("s1", [tool])
        adapter = OpenAIAdapter(sdk)
        _stub_executor(adapter, {"success": True})

        await adapter.execute_action("s1", "btn", {})

        call_args = sdk.refresh_schemas.await_args
        assert call_args is not None
        # Called as refresh_schemas("s1") — one positional, no extra None
        assert call_args.args == ("s1",)
        assert call_args.kwargs == {}

    @pytest.mark.asyncio
    async def test_anthropic_refresh_single_arg(self):
        tool = _make_tool("btn", action="click")
        sdk = _make_fake_sdk("s1", [tool])
        adapter = AnthropicAdapter(sdk)
        _stub_executor(adapter, {"success": True})

        await adapter.execute_action("s1", "btn", {})

        call_args = sdk.refresh_schemas.await_args
        assert call_args.args == ("s1",)
        assert call_args.kwargs == {}

    @pytest.mark.asyncio
    async def test_gemini_refresh_single_arg(self):
        tool = _make_tool("btn", action="click")
        sdk = _make_fake_sdk("s1", [tool])
        adapter = GeminiAdapter(sdk)
        _stub_executor(adapter, {"success": True})

        await adapter.execute_action("s1", "btn", {})

        call_args = sdk.refresh_schemas.await_args
        assert call_args.args == ("s1",)
        assert call_args.kwargs == {}

    @pytest.mark.asyncio
    async def test_bedrock_refresh_single_arg(self):
        tool = _make_tool("btn", action="click")
        sdk = _make_fake_sdk("s1", [tool])
        adapter = BedrockAdapter(sdk)
        _stub_executor(adapter, {"success": True})

        await adapter.execute_action("s1", "btn", {})

        call_args = sdk.refresh_schemas.await_args
        assert call_args.args == ("s1",)
        assert call_args.kwargs == {}
