"""Tests for the refactored CrewAI, AutoGen, and LangChain adapters.

All tests use lightweight mock doubles; no real browser, network traffic, or
optional dependency installation is required.  Tests that need CrewAI or
LangChain are skipped gracefully via ``pytest.importorskip`` / conditional
skip markers when the packages are absent.

Coverage goals
--------------
- ``CREWAI_AVAILABLE``, ``LANGCHAIN_AVAILABLE`` flags are set (bool).
- All three adapters subclass :class:`~hydra_aci.adapters.base.BaseAdapter`.
- Canonical error shape ``{"success": False, "error": "..."}`` returned when
  session or tool is missing.
- :class:`~hydra_aci.adapters.langchain_tools.HydraExecuteTool._run` works when
  no running event loop is present (mocked ``sdk.execute``).
- :func:`_run_coroutine_sync` in both ``langchain_tools`` and ``crewai``
  dispatches to a worker thread when called from inside a running loop.
- :class:`~hydra_aci.adapters.autogen.AutoGenAdapter` ``create_functions``
  routes execution through ``_execute_and_refresh``.
"""

from __future__ import annotations

import pytest
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock


# ---------------------------------------------------------------------------
# Shared test helpers
# ---------------------------------------------------------------------------

def _make_fake_page() -> MagicMock:
    return MagicMock(name="FakePage")


def _make_fake_enclave(page: Any) -> MagicMock:
    enc = MagicMock(name="FakeEnclave")
    enc.page = page
    return enc


def _make_tool(name: str, action: str = "click") -> Dict[str, Any]:
    return {
        "name": name,
        "description": f"Desc for {name}",
        "parameters": {
            "type": "object",
            "properties": {
                "value": {"type": "string", "description": "A value"},
            },
            "required": [],
        },
        "meta": {"action": action},
    }


def _make_capability() -> Dict[str, Any]:
    return {
        "id": "cap_route_products",
        "name": "shop.example__route_products",
        "namespace": "shop.example",
        "tool_name": "route_products",
        "description": "Navigate to the products route",
        "input_schema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "Product category"},
            },
            "required": [],
        },
        "source_type": "route_transition",
        "auth_required": False,
        "side_effect": "browser_navigation",
        "confidence": 0.82,
        "verifier": {"type": "postcondition", "checks": ["url_hash"]},
        "fallback_chain": ["browser_action"],
        "redaction_policy": {"sensitive_input_fields": []},
        "meta": {"source_head": "H2", "source_type": "route_transition"},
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
    sdk.execute = AsyncMock(
        name="sdk.execute",
        return_value={"success": True, "trace": "trace-abc"},
    )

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
# Module-level flag tests (no optional deps needed)
# ---------------------------------------------------------------------------

class TestAvailabilityFlags:
    """CREWAI_AVAILABLE and LANGCHAIN_AVAILABLE must be booleans."""

    def test_crewai_available_is_bool(self):
        from hydra_aci.adapters.crewai import CREWAI_AVAILABLE
        assert isinstance(CREWAI_AVAILABLE, bool)

    def test_langchain_available_is_bool(self):
        from hydra_aci.adapters.langchain_tools import LANGCHAIN_AVAILABLE
        assert isinstance(LANGCHAIN_AVAILABLE, bool)


# ---------------------------------------------------------------------------
# BaseAdapter inheritance
# ---------------------------------------------------------------------------

class TestInheritance:
    def test_crewai_adapter_subclasses_base(self):
        from hydra_aci.adapters.base import BaseAdapter
        from hydra_aci.adapters.crewai import CrewAIToolAdapter
        assert issubclass(CrewAIToolAdapter, BaseAdapter)

    def test_autogen_adapter_subclasses_base(self):
        from hydra_aci.adapters.base import BaseAdapter
        from hydra_aci.adapters.autogen import AutoGenAdapter
        assert issubclass(AutoGenAdapter, BaseAdapter)


# ---------------------------------------------------------------------------
# Canonical error shape
# ---------------------------------------------------------------------------

class TestCanonicalErrorShape:
    """Adapters must return {"success": False, "error": "..."} on failure."""

    @pytest.mark.asyncio
    async def test_crewai_execute_action_missing_session(self):
        from hydra_aci.adapters.crewai import CrewAIToolAdapter
        sdk = _make_fake_sdk(include_session=False)
        adapter = CrewAIToolAdapter(sdk)
        # Stub executor so we don't touch the real one
        adapter.executor = MagicMock()
        adapter.executor.execute = AsyncMock(return_value={"success": True})

        result = await adapter.execute_action("ghost", "some_tool", {})
        assert result["success"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_autogen_execute_action_missing_session(self):
        from hydra_aci.adapters.autogen import AutoGenAdapter
        sdk = _make_fake_sdk(include_session=False)
        adapter = AutoGenAdapter(sdk)
        adapter.executor = MagicMock()
        adapter.executor.execute = AsyncMock(return_value={"success": True})

        result = await adapter.execute_action("ghost", "some_tool", {})
        assert result["success"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_crewai_execute_action_missing_tool(self):
        from hydra_aci.adapters.crewai import CrewAIToolAdapter
        sdk = _make_fake_sdk("s1", [_make_tool("real_tool")])
        adapter = CrewAIToolAdapter(sdk)
        adapter.executor = MagicMock()
        adapter.executor.execute = AsyncMock(return_value={"success": True})

        result = await adapter.execute_action("s1", "ghost_tool", {})
        assert result["success"] is False
        assert "ghost_tool" in result["error"]

    @pytest.mark.asyncio
    async def test_autogen_execute_action_missing_tool(self):
        from hydra_aci.adapters.autogen import AutoGenAdapter
        sdk = _make_fake_sdk("s1", [_make_tool("real_tool")])
        adapter = AutoGenAdapter(sdk)
        adapter.executor = MagicMock()
        adapter.executor.execute = AsyncMock(return_value={"success": True})

        result = await adapter.execute_action("s1", "ghost_tool", {})
        assert result["success"] is False
        assert "ghost_tool" in result["error"]


# ---------------------------------------------------------------------------
# LangChain _run works outside running loop
# ---------------------------------------------------------------------------

class TestLangchainRunNoLoop:
    """HydraExecuteTool._run must not crash when called without a running loop."""

    def test_run_returns_trace_string_with_mocked_sdk(self):
        """_run calls sdk.execute and returns trace summary."""
        pytest.importorskip(
            "langchain_core",
            reason="langchain-core not installed; skipping",
        )

        from hydra_aci.adapters.langchain_tools import HydraExecuteTool

        sdk = _make_fake_sdk()
        tool = HydraExecuteTool(sdk=sdk)

        result = tool._run(target="https://example.com", goal="click login")

        assert isinstance(result, str)
        assert "trace" in result.lower()
        sdk.execute.assert_awaited_once()

    def test_run_passes_correct_args_to_sdk(self):
        pytest.importorskip(
            "langchain_core",
            reason="langchain-core not installed; skipping",
        )
        from hydra_aci.adapters.langchain_tools import HydraExecuteTool

        sdk = _make_fake_sdk()
        tool = HydraExecuteTool(sdk=sdk)
        tool._run(target="https://x.com", goal="search", mode="fast")

        call_kwargs = sdk.execute.await_args.kwargs
        assert call_kwargs.get("target") == "https://x.com"
        assert call_kwargs.get("goal") == "search"
        assert call_kwargs.get("mode") == "fast"


# ---------------------------------------------------------------------------
# _run_coroutine_sync handles running loop via thread dispatch
# ---------------------------------------------------------------------------

class TestRunCoroutineSync:
    """_run_coroutine_sync must work both inside and outside a running loop."""

    def test_works_outside_running_loop(self):
        from hydra_aci.adapters.langchain_tools import _run_coroutine_sync

        async def _coro() -> int:
            return 42

        assert _run_coroutine_sync(_coro()) == 42

    @pytest.mark.asyncio
    async def test_works_inside_running_loop(self):
        """When called from within an async context, must use thread dispatch."""
        from hydra_aci.adapters.langchain_tools import _run_coroutine_sync

        async def _coro() -> str:
            return "hello"

        # We are now inside asyncio's event loop (pytest-asyncio runs us here)
        result = _run_coroutine_sync(_coro())
        assert result == "hello"

    def test_crewai_run_coroutine_sync_works_outside_loop(self):
        from hydra_aci.adapters.crewai import _run_coroutine_sync

        async def _coro() -> int:
            return 99

        assert _run_coroutine_sync(_coro()) == 99

    @pytest.mark.asyncio
    async def test_crewai_run_coroutine_sync_works_inside_loop(self):
        from hydra_aci.adapters.crewai import _run_coroutine_sync

        async def _coro() -> str:
            return "crewai"

        result = _run_coroutine_sync(_coro())
        assert result == "crewai"


# ---------------------------------------------------------------------------
# AutoGen create_functions routes through _execute_and_refresh
# ---------------------------------------------------------------------------

class TestAutogenCreateFunctions:
    @pytest.mark.asyncio
    async def test_create_functions_returns_callable_per_tool(self):
        from hydra_aci.adapters.autogen import AutoGenAdapter

        tools = [_make_tool("click_btn", "click"), _make_tool("type_text", "type")]
        sdk = _make_fake_sdk("s1", tools)
        adapter = AutoGenAdapter(sdk)
        # Stub _execute_and_refresh so we don't need a real executor
        adapter._execute_and_refresh = AsyncMock(
            return_value={"success": True, "data": "ok"}
        )

        funcs = adapter.create_functions("s1")
        assert len(funcs) == 2

        # Call the first one; should delegate to _execute_and_refresh
        result = await funcs[0](value="x")
        adapter._execute_and_refresh.assert_awaited()
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_create_functions_names_match_tools(self):
        from hydra_aci.adapters.autogen import AutoGenAdapter

        tools = [_make_tool("my_action", "click")]
        sdk = _make_fake_sdk("s1", tools)
        adapter = AutoGenAdapter(sdk)
        adapter._execute_and_refresh = AsyncMock(
            return_value={"success": True}
        )

        funcs = adapter.create_functions("s1")
        assert funcs[0].__name__ == "my_action"

    def test_create_functions_empty_session_returns_empty(self):
        from hydra_aci.adapters.autogen import AutoGenAdapter

        sdk = _make_fake_sdk("s1", [])
        adapter = AutoGenAdapter(sdk)
        funcs = adapter.create_functions("s1")
        assert funcs == []

    def test_create_functions_missing_session_returns_empty(self):
        from hydra_aci.adapters.autogen import AutoGenAdapter

        sdk = _make_fake_sdk(include_session=False)
        adapter = AutoGenAdapter(sdk)
        funcs = adapter.create_functions("ghost")
        assert funcs == []


class TestFrameworkFromCapabilities:
    def test_autogen_from_capabilities_preserves_execution_hint_metadata(self):
        from hydra_aci.adapters.autogen import AutoGenAdapter

        sdk = _make_fake_sdk("s1", [])
        adapter = AutoGenAdapter(sdk)

        result = adapter.from_capabilities([_make_capability()])

        assert result[0]["function"]["name"] == "route_products"
        assert result[0]["function"]["parameters"]["properties"]["category"]["type"] == "string"
        hint = result[0]["execution_hint"]
        assert hint["source_head"] == "H2"
        assert hint["source_type"] == "route_transition"
        assert hint["capability_id"] == "cap_route_products"

    def test_crewai_from_capabilities_preserves_hydra_metadata(self):
        from hydra_aci.adapters.crewai import CrewAIToolAdapter

        sdk = _make_fake_sdk("s1", [])
        adapter = CrewAIToolAdapter(sdk)

        result = adapter.from_capabilities([_make_capability()])

        assert result[0]["name"] == "route_products"
        assert result[0]["parameters"]["properties"]["category"]["type"] == "string"
        assert result[0]["meta"]["hydra"]["source_head"] == "H2"

    def test_langchain_module_from_capabilities_returns_capability_tool_specs(self):
        from hydra_aci.adapters import langchain_tools

        result = langchain_tools.from_capabilities([_make_capability()])

        assert result[0]["name"] == "route_products"
        assert result[0]["parameters"]["properties"]["category"]["type"] == "string"
        assert result[0]["meta"]["hydra"]["source_type"] == "route_transition"


# ---------------------------------------------------------------------------
# CrewAI format_tools uses _normalize_parameters
# ---------------------------------------------------------------------------

class TestCrewAIFormatTools:
    def test_format_tools_empty_session(self):
        from hydra_aci.adapters.crewai import CrewAIToolAdapter

        sdk = _make_fake_sdk(include_session=False)
        adapter = CrewAIToolAdapter(sdk)
        assert adapter.format_tools("ghost") == []

    def test_format_tools_returns_normalized_params(self):
        from hydra_aci.adapters.crewai import CrewAIToolAdapter

        # Tool without "type" in parameters — should be filled in
        tool = {
            "name": "bare_tool",
            "description": "A bare tool",
            "parameters": {"properties": {"x": {"type": "string"}}},
            "meta": {"action": "click"},
        }
        sdk = _make_fake_sdk("s1", [tool])
        adapter = CrewAIToolAdapter(sdk)

        result = adapter.format_tools("s1")
        assert len(result) == 1
        params = result[0]["parameters"]
        assert params["type"] == "object"
        assert "required" in params

    @pytest.mark.asyncio
    async def test_execute_action_hydra_execute_routes_to_sdk(self):
        from hydra_aci.adapters.crewai import CrewAIToolAdapter

        sdk = _make_fake_sdk()
        adapter = CrewAIToolAdapter(sdk)

        result = await adapter.execute_action(
            "s1", "hydra_execute", {"target": "https://x.com", "goal": "do it"}
        )
        assert result["success"] is True
        sdk.execute.assert_awaited_once()


# ---------------------------------------------------------------------------
# CrewAI create_crewai_tools — skipped if crewai absent
# ---------------------------------------------------------------------------

class TestCrewAICreateTools:
    def test_create_crewai_tools_raises_if_not_available(self):
        from hydra_aci.adapters.crewai import CREWAI_AVAILABLE, CrewAIToolAdapter

        if CREWAI_AVAILABLE:
            pytest.skip("crewai is installed; testing missing-dep path only")

        sdk = _make_fake_sdk()
        adapter = CrewAIToolAdapter(sdk)
        with pytest.raises(ImportError, match="crewai"):
            adapter.create_crewai_tools("s1")

    def test_create_crewai_tools_raises_for_missing_session(self):
        from hydra_aci.adapters.crewai import CREWAI_AVAILABLE, CrewAIToolAdapter

        if not CREWAI_AVAILABLE:
            pytest.skip("crewai not installed")

        sdk = _make_fake_sdk(include_session=False)
        adapter = CrewAIToolAdapter(sdk)
        with pytest.raises(ValueError, match="not found"):
            adapter.create_crewai_tools("ghost")

    def test_create_crewai_tools_returns_tool_instances(self):
        from hydra_aci.adapters.crewai import CREWAI_AVAILABLE, CrewAIToolAdapter

        if not CREWAI_AVAILABLE:
            pytest.skip("crewai not installed")

        from crewai.tools import BaseTool as CrewAIBaseTool

        tools = [_make_tool("click_x", "click")]
        sdk = _make_fake_sdk("s1", tools)
        adapter = CrewAIToolAdapter(sdk)

        crewai_tools = adapter.create_crewai_tools("s1")
        assert len(crewai_tools) == 1
        assert isinstance(crewai_tools[0], CrewAIBaseTool)
        assert crewai_tools[0].name == "click_x"

    def test_created_tool_run_calls_execute_and_refresh(self):
        """_run on a created tool must route through _execute_and_refresh."""
        from hydra_aci.adapters.crewai import CREWAI_AVAILABLE, CrewAIToolAdapter

        if not CREWAI_AVAILABLE:
            pytest.skip("crewai not installed")

        tools = [_make_tool("click_btn", "click")]
        sdk = _make_fake_sdk("s1", tools)
        adapter = CrewAIToolAdapter(sdk)

        # Stub _execute_and_refresh
        async def _fake_exec(session_id, tool_name, kwargs):
            return {"success": True, "tool": tool_name}

        adapter._execute_and_refresh = _fake_exec

        crewai_tools = adapter.create_crewai_tools("s1")
        # _run is sync — call it directly
        result_str = crewai_tools[0]._run(value="test")
        assert "success" in result_str
        assert "click_btn" in result_str
