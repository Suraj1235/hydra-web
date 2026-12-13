"""Tests for hydra_aci.adapters.base.BaseAdapter.

Uses lightweight fake SDK/session/executor doubles — no real browser or
network traffic.
"""

from __future__ import annotations

import pytest
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

from hydra_aci.adapters.base import BaseAdapter


# ---------------------------------------------------------------------------
# Minimal fakes
# ---------------------------------------------------------------------------

def _make_fake_page() -> MagicMock:
    """Return a mock object standing in for a Playwright Page."""
    return MagicMock(name="FakePage")


def _make_tool(name: str, action: str = "click") -> Dict[str, Any]:
    return {
        "name": name,
        "description": f"Tool {name}",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {"action": action},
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


def _make_capability() -> Dict[str, Any]:
    """Canonical capability fixture with secret-bearing raw metadata."""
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
        "source_type": "observed_xhr",
        "auth_required": True,
        "side_effect": "read",
        "confidence": 0.91,
        "verifier": {"type": "schema", "checks": ["status"]},
        "fallback_chain": ["browser_probe", "browser_action"],
        "redaction_policy": {"sensitive_input_fields": ["token"]},
        "meta": {
            "source_head": "H3",
            "source_type": "observed_xhr",
            "url": "https://api.example.test/orders?token=HYDRA_CANARY_SECRET",
            "headers": {"Authorization": "Bearer HYDRA_CANARY_SECRET"},
            "post_data": {"secret": "HYDRA_CANARY_SECRET"},
        },
    }


def _make_fake_enclave(page: Any) -> MagicMock:
    enclave = MagicMock(name="FakeEnclave")
    enclave.page = page
    return enclave


def _make_fake_sdk(
    session_id: str = "sess-1",
    tools: List[Dict[str, Any]] | None = None,
    *,
    include_session: bool = True,
) -> MagicMock:
    """Build a minimal fake SDK with kernel.sessions.get returning a canned session."""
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


# ---------------------------------------------------------------------------
# Concrete subclass used in tests (format_tools / format_static_tool must
# be implemented to instantiate the adapter; other behaviour lives in base).
# ---------------------------------------------------------------------------

class _ConcreteAdapter(BaseAdapter):
    """Minimal concrete subclass so we can instantiate BaseAdapter."""

    def format_tools(self, session_id: str) -> list:
        return []

    def format_static_tool(self) -> dict:
        return {"name": "hydra_execute"}


# ===========================================================================
# _normalize_parameters
# ===========================================================================

class TestNormalizeParameters:
    def test_fills_all_defaults_when_empty(self):
        result = BaseAdapter._normalize_parameters({})
        assert result == {"type": "object", "properties": {}, "required": []}

    def test_fills_missing_type_only(self):
        params = {"properties": {"x": {}}, "required": ["x"]}
        result = BaseAdapter._normalize_parameters(params)
        assert result["type"] == "object"
        assert result["properties"] == {"x": {}}
        assert result["required"] == ["x"]

    def test_fills_missing_properties_only(self):
        params = {"type": "object", "required": []}
        result = BaseAdapter._normalize_parameters(params)
        assert result["properties"] == {}

    def test_fills_missing_required_only(self):
        params = {"type": "object", "properties": {"y": {}}}
        result = BaseAdapter._normalize_parameters(params)
        assert result["required"] == []

    def test_does_not_overwrite_existing_values(self):
        params = {"type": "array", "properties": {"z": {}}, "required": ["z"]}
        result = BaseAdapter._normalize_parameters(params)
        assert result["type"] == "array"
        assert result["required"] == ["z"]

    def test_returns_same_dict_instance(self):
        params: Dict[str, Any] = {}
        result = BaseAdapter._normalize_parameters(params)
        assert result is params


# ===========================================================================
# Canonical capability bridge
# ===========================================================================

class TestCapabilityDescriptors:
    def test_capabilities_to_tool_descriptors_preserves_schema_and_hydra_metadata(self):
        sdk = _make_fake_sdk()
        adapter = _ConcreteAdapter(sdk)

        result = adapter.capabilities_to_tool_descriptors([_make_capability()])

        assert len(result) == 1
        descriptor = result[0]
        assert descriptor["name"] == "list_orders"
        assert descriptor["description"] == "List customer orders"
        assert descriptor["parameters"]["properties"]["status"]["type"] == "string"
        hydra = descriptor["meta"]["hydra"]
        assert hydra["capability_id"] == "cap_orders_list"
        assert hydra["capability_name"] == "shop.example__list_orders"
        assert hydra["source_head"] == "H3"
        assert hydra["source_type"] == "observed_xhr"
        assert hydra["side_effect"] == "read"
        assert hydra["confidence"] == 0.91

    def test_capabilities_to_tool_descriptors_redacts_secret_bearing_metadata(self):
        import json

        sdk = _make_fake_sdk()
        adapter = _ConcreteAdapter(sdk)

        result = adapter.capabilities_to_tool_descriptors([_make_capability()])
        payload = json.dumps(result, sort_keys=True)

        assert "HYDRA_CANARY_SECRET" not in payload
        assert "Authorization" not in payload
        assert "post_data" not in payload
        assert "token=" not in payload


# ===========================================================================
# _resolve_tool
# ===========================================================================

class TestResolveTool:
    def test_found_returns_page_and_meta(self):
        tool = _make_tool("click_submit", action="click")
        sdk = _make_fake_sdk("s1", [tool])
        adapter = _ConcreteAdapter(sdk)

        page, meta = adapter._resolve_tool("s1", "click_submit")

        assert page is sdk.kernel.sessions.get("s1")["enclave"].page
        assert meta["action"] == tool["meta"]["action"]
        assert meta["capability_id"].startswith("cap_")
        assert meta["semantic_fingerprint"].startswith("sha256:")

    def test_missing_session_raises_key_error(self):
        sdk = _make_fake_sdk(include_session=False)
        adapter = _ConcreteAdapter(sdk)

        with pytest.raises(KeyError, match="not found"):
            adapter._resolve_tool("ghost", "any_tool")

    def test_missing_tool_raises_key_error(self):
        sdk = _make_fake_sdk("s2", [_make_tool("real_tool")])
        adapter = _ConcreteAdapter(sdk)

        with pytest.raises(KeyError, match="ghost_tool"):
            adapter._resolve_tool("s2", "ghost_tool")

    def test_empty_tool_list_raises_key_error(self):
        sdk = _make_fake_sdk("s3", [])
        adapter = _ConcreteAdapter(sdk)

        with pytest.raises(KeyError):
            adapter._resolve_tool("s3", "anything")

    def test_existing_registry_is_the_only_listing_and_execution_authority(self):
        from hydra_aci.runtime.bindings import executable_from_legacy_tool
        from hydra_aci.runtime.registry import CapabilityRegistry

        registered = _make_tool("registered", action="click")
        registered["meta"].update(
            {"role": "button", "target_name": "Registered", "selector": "#real"}
        )
        conflicting_jit = _make_tool("jit_only", action="evaluate_js")
        sdk = _make_fake_sdk("registry-session", [conflicting_jit])
        session = sdk.kernel.sessions.get("registry-session")
        entry = executable_from_legacy_tool(
            registered,
            namespace="fixture",
            origin="https://example.com",
        )
        session["capability_registry"] = CapabilityRegistry.build((entry,))
        adapter = _ConcreteAdapter(sdk)

        descriptors = adapter._session_tool_descriptors("registry-session")
        assert [item["name"] for item in descriptors] == ["registered"]
        page, meta = adapter._resolve_tool("registry-session", "registered")
        assert page is session["enclave"].page
        assert meta["action"] == "click"
        assert meta["selector"] == "#real"
        with pytest.raises(KeyError, match="jit_only"):
            adapter._resolve_tool("registry-session", "jit_only")

    def test_legacy_registry_publication_failure_does_not_install_candidate(self):
        sdk = _make_fake_sdk("atomic-legacy", [_make_tool("candidate")])
        session = sdk.kernel.sessions.get("atomic-legacy")
        runtime = MagicMock()
        runtime.replace_registry.side_effect = RuntimeError("publish failed")
        session["runtime"] = runtime
        adapter = _ConcreteAdapter(sdk)

        with pytest.raises(RuntimeError, match="publish failed"):
            adapter._session_registry("atomic-legacy", session)

        assert "capability_registry" not in session


# ===========================================================================
# _execute_and_refresh
# ===========================================================================

class TestExecuteAndRefresh:
    """_execute_and_refresh must call refresh_schemas on success+mutating action,
    skip it on success+non-mutating action, and return a canonical error dict
    on resolution failure.
    """

    def _make_adapter_with_executor(
        self,
        sdk: MagicMock,
        executor_result: Dict[str, Any],
    ) -> _ConcreteAdapter:
        """Return an adapter whose ActionExecutor is stubbed out."""
        adapter = _ConcreteAdapter(sdk)
        adapter.executor = MagicMock(name="FakeExecutor")
        adapter.executor.execute = AsyncMock(return_value=executor_result)
        return adapter

    @pytest.mark.asyncio
    async def test_real_sdk_execution_authority_receives_registry_entry(self):
        from hydra_aci.runtime.bindings import executable_from_legacy_tool
        from hydra_aci.runtime.registry import CapabilityRegistry

        tool = _make_tool("brokered", action="mcp_app_call")
        tool["meta"].update({"app_name": "fixture", "upstream_tool": "search"})
        sdk = _make_fake_sdk("authority", [])
        session = sdk.kernel.sessions.get("authority")
        entry = executable_from_legacy_tool(
            tool,
            namespace="fixture",
            origin="https://example.com",
        )
        session["capability_registry"] = CapabilityRegistry.build((entry,))
        sdk._execute_registry_entry = AsyncMock(
            return_value={"success": True, "source": "sdk"}
        )
        adapter = self._make_adapter_with_executor(
            sdk,
            {"success": False, "source": "adapter"},
        )

        result = await adapter._execute_and_refresh(
            "authority",
            "brokered",
            {"query": "hydra"},
        )

        assert result == {"success": True, "source": "sdk"}
        sdk._execute_registry_entry.assert_awaited_once_with(
            "authority",
            session,
            entry,
            {"query": "hydra"},
        )
        adapter.executor.execute.assert_not_awaited()

    # --- refresh triggered ---

    @pytest.mark.asyncio
    async def test_refresh_called_on_success_click(self):
        tool = _make_tool("btn_ok", action="click")
        sdk = _make_fake_sdk("s1", [tool])
        adapter = self._make_adapter_with_executor(sdk, {"success": True})

        result = await adapter._execute_and_refresh("s1", "btn_ok", {})

        assert result == {"success": True}
        sdk.refresh_schemas.assert_awaited_once_with("s1")

    @pytest.mark.asyncio
    async def test_refresh_called_on_success_type(self):
        tool = _make_tool("input_user", action="type")
        sdk = _make_fake_sdk("s2", [tool])
        adapter = self._make_adapter_with_executor(sdk, {"success": True})

        await adapter._execute_and_refresh("s2", "input_user", {"value": "hello"})

        sdk.refresh_schemas.assert_awaited_once_with("s2")

    @pytest.mark.asyncio
    async def test_refresh_called_on_success_id_click(self):
        tool = _make_tool("btn_id", action="id_click")
        sdk = _make_fake_sdk("s3", [tool])
        adapter = self._make_adapter_with_executor(sdk, {"success": True})

        await adapter._execute_and_refresh("s3", "btn_id", {})

        sdk.refresh_schemas.assert_awaited_once_with("s3")

    # --- refresh NOT triggered ---

    @pytest.mark.asyncio
    async def test_no_refresh_on_failed_action(self):
        tool = _make_tool("btn_fail", action="click")
        sdk = _make_fake_sdk("s4", [tool])
        adapter = self._make_adapter_with_executor(sdk, {"success": False, "error": "timed out"})

        result = await adapter._execute_and_refresh("s4", "btn_fail", {})

        assert result["success"] is False
        sdk.refresh_schemas.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_refresh_on_non_mutating_action(self):
        tool = _make_tool("scrape_data", action="extract")
        sdk = _make_fake_sdk("s5", [tool])
        adapter = self._make_adapter_with_executor(sdk, {"success": True, "data": "x"})

        result = await adapter._execute_and_refresh("s5", "scrape_data", {})

        assert result["success"] is True
        sdk.refresh_schemas.assert_not_awaited()

    # --- canonical error on resolution failure ---

    @pytest.mark.asyncio
    async def test_returns_canonical_error_when_session_missing(self):
        sdk = _make_fake_sdk(include_session=False)
        adapter = self._make_adapter_with_executor(sdk, {"success": True})

        result = await adapter._execute_and_refresh("nonexistent", "any_tool", {})

        assert result["success"] is False
        assert "nonexistent" in result["error"]
        adapter.executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_canonical_error_when_tool_missing(self):
        sdk = _make_fake_sdk("s6", [_make_tool("real_tool")])
        adapter = self._make_adapter_with_executor(sdk, {"success": True})

        result = await adapter._execute_and_refresh("s6", "missing_tool", {})

        assert result["success"] is False
        assert "missing_tool" in result["error"]
        adapter.executor.execute.assert_not_awaited()


# ===========================================================================
# error() helper
# ===========================================================================

class TestErrorHelper:
    def test_returns_correct_shape(self):
        result = BaseAdapter.error("something went wrong")
        assert result == {"success": False, "error": "something went wrong"}

    def test_success_is_false(self):
        assert BaseAdapter.error("x")["success"] is False


# ===========================================================================
# Abstract methods raise NotImplementedError
# ===========================================================================

class TestAbstractMethods:
    def test_format_tools_raises_if_not_overridden(self):
        class Bare(BaseAdapter):
            pass

        sdk = _make_fake_sdk()
        adapter = object.__new__(Bare)
        BaseAdapter.__init__(adapter, sdk)

        with pytest.raises(NotImplementedError):
            adapter.format_tools("s1")

    def test_format_static_tool_raises_if_not_overridden(self):
        class Bare(BaseAdapter):
            pass

        sdk = _make_fake_sdk()
        adapter = object.__new__(Bare)
        BaseAdapter.__init__(adapter, sdk)

        with pytest.raises(NotImplementedError):
            adapter.format_static_tool()


# ===========================================================================
# Class-level attributes
# ===========================================================================

class TestClassAttributes:
    def test_hydra_execute_description_is_non_empty_string(self):
        assert isinstance(BaseAdapter.HYDRA_EXECUTE_DESCRIPTION, str)
        assert len(BaseAdapter.HYDRA_EXECUTE_DESCRIPTION) > 10

    def test_sdk_and_executor_set_in_init(self):
        sdk = _make_fake_sdk()
        adapter = _ConcreteAdapter(sdk)
        assert adapter.sdk is sdk
        assert adapter.executor is not None
