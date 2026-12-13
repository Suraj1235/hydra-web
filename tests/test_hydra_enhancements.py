import pytest
import unittest.mock as mock

from hydra_aci.sdk import HydraSDK
from hydra_aci.heads.head4_schema import SchemaEngine
from hydra_aci.adapters.mcp import MCPAdapter
from hydra_aci.adapters.antigravity import AntiGravityAdapter
from hydra_aci.side_effects import capability_fingerprint

# Reuse existing mock structures
from tests.test_hydra_cases import MockPage


def _make_mock_sdk():
    """A mock SDK whose H7 router reports NO challenge, so the executor's
    post-action challenge checkpoint (added with the stricter verification
    path) does not false-positive on ``mock.Mock()``'s auto-truthy
    ``router.detect_challenge()``. Production returns ``None`` for a clean page;
    these adapter-action unit tests intend exactly that "no challenge" case.
    """
    m = mock.Mock()
    m.router.detect_challenge = mock.AsyncMock(return_value=None)
    return m


def _grant_runtime_approval(executor, session_id, meta, arguments):
    executor.approvals.grant(
        session_id,
        capability_fingerprint(meta),
        arguments,
        ttl_seconds=30,
    )


def _capabilities_from_tools(jit_tools):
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
        for tool in jit_tools
    ]

@pytest.mark.asyncio
async def test_head4_generates_evaluate_js_and_scroll():
    engine = SchemaEngine()
    tree = {"role": "RootWebArea", "children": []}
    tools = engine.compile_schema(tree)
    
    tool_names = [t["name"] for t in tools]
    assert "evaluate_javascript" in tool_names
    assert "scroll_page" in tool_names

@pytest.mark.asyncio
async def test_mcp_adapter_evaluate_js_action():
    mock_sdk = _make_mock_sdk()
    mock_page = MockPage()
    # Mock playwright page.evaluate to return calculation result
    mock_page.evaluate = mock.AsyncMock(return_value=42)
    mock_sdk.refresh_schemas = mock.AsyncMock()
    
    tool_meta = {"action": "evaluate_js"}
    arguments = {"expression": "2 + 2"}
    jit_tools = [{"name": "evaluate_javascript", "description": "eval", "meta": tool_meta}]
    mock_sdk.kernel.sessions = {
        "s_js": {"capabilities": _capabilities_from_tools(jit_tools), "enclave": mock.Mock(page=mock_page)}
    }
    
    adapter = MCPAdapter(mock_sdk)
    _page, governed_meta = adapter._resolve_tool("s_js", "evaluate_javascript")
    _grant_runtime_approval(adapter.executor, "s_js", governed_meta, arguments)

    resp = await adapter.call_tool("s_js", "evaluate_javascript", arguments)
    assert resp["isError"] is False
    assert "Result: 42" in resp["content"][0]["text"]
    mock_page.evaluate.assert_called_once_with("2 + 2")

@pytest.mark.asyncio
async def test_mcp_adapter_scroll_action():
    mock_sdk = _make_mock_sdk()
    mock_page = MockPage()
    mock_page.evaluate = mock.AsyncMock()
    camouflage = mock.Mock()
    camouflage.human_scroll = mock.AsyncMock()
    mock_sdk.refresh_schemas = mock.AsyncMock()
    
    tool_meta = {"action": "scroll"}
    arguments = {"x": 10, "y": 100}
    jit_tools = [{"name": "scroll_page", "description": "scroll", "meta": tool_meta}]
    mock_sdk.kernel.sessions = {
        "s_scroll": {
            "capabilities": _capabilities_from_tools(jit_tools),
            "enclave": mock.Mock(page=mock_page),
            "camouflage": camouflage,
        }
    }
    
    adapter = MCPAdapter(mock_sdk)
    _grant_runtime_approval(adapter.executor, "s_scroll", tool_meta, arguments)

    resp = await adapter.call_tool("s_scroll", "scroll_page", arguments)
    assert resp["isError"] is False
    camouflage.human_scroll.assert_awaited_once_with(mock_page, 10, 100)
    mock_page.evaluate.assert_not_called()

@pytest.mark.asyncio
async def test_antigravity_adapter_evaluate_js_action():
    mock_sdk = _make_mock_sdk()
    mock_page = MockPage()
    mock_page.evaluate = mock.AsyncMock(return_value="hello")
    mock_sdk.refresh_schemas = mock.AsyncMock()
    
    tool_meta = {"action": "evaluate_js"}
    arguments = {"expression": "console.log('hi')"}
    jit_tools = [{"name": "evaluate_javascript", "description": "eval", "meta": tool_meta}]
    mock_sdk.kernel.sessions = {
        "s_ag_js": {"capabilities": _capabilities_from_tools(jit_tools), "enclave": mock.Mock(page=mock_page)}
    }
    
    adapter = AntiGravityAdapter(mock_sdk)
    _page, governed_meta = adapter._resolve_tool("s_ag_js", "evaluate_javascript")
    _grant_runtime_approval(adapter.executor, "s_ag_js", governed_meta, arguments)

    resp = await adapter.execute_action("s_ag_js", "evaluate_javascript", arguments)
    assert resp["success"] is True
    assert "Result: hello" in resp["details"]

@pytest.mark.asyncio
async def test_antigravity_adapter_scroll_action():
    mock_sdk = _make_mock_sdk()
    mock_page = MockPage()
    mock_page.evaluate = mock.AsyncMock()
    camouflage = mock.Mock()
    camouflage.human_scroll = mock.AsyncMock()
    mock_sdk.refresh_schemas = mock.AsyncMock()
    
    tool_meta = {"action": "scroll"}
    arguments = {"x": 0, "y": 500}
    jit_tools = [{"name": "scroll_page", "description": "scroll", "meta": tool_meta}]
    mock_sdk.kernel.sessions = {
        "s_ag_scroll": {
            "capabilities": _capabilities_from_tools(jit_tools),
            "enclave": mock.Mock(page=mock_page),
            "camouflage": camouflage,
        }
    }
    
    adapter = AntiGravityAdapter(mock_sdk)
    _grant_runtime_approval(adapter.executor, "s_ag_scroll", tool_meta, arguments)

    resp = await adapter.execute_action("s_ag_scroll", "scroll_page", arguments)
    assert resp["success"] is True
    camouflage.human_scroll.assert_awaited_once_with(mock_page, 0, 500)
    mock_page.evaluate.assert_not_called()

@pytest.mark.asyncio
async def test_sdk_screenshot_generation():
    sdk = HydraSDK()
    mock_page = MockPage()
    mock_page.screenshot = mock.AsyncMock()

    await sdk._capture("test-screen-sess", mock_page)

    mock_page.screenshot.assert_awaited_once()
    final_call_args = mock_page.screenshot.call_args
    assert "final.png" in final_call_args.kwargs["path"]

@pytest.mark.asyncio
async def test_head4_generates_extract_content():
    engine = SchemaEngine()
    tree = {"role": "RootWebArea", "children": []}
    tools = engine.compile_schema(tree)
    
    tool_names = [t["name"] for t in tools]
    assert "extract_page_content" in tool_names

@pytest.mark.asyncio
async def test_mcp_adapter_extract_content_action():
    mock_sdk = _make_mock_sdk()
    mock_page = MockPage()
    # Mock playwright page.evaluate to return clean markdown/text
    mock_page.evaluate = mock.AsyncMock(return_value="Clean LLM text")
    mock_sdk.refresh_schemas = mock.AsyncMock()
    
    jit_tools = [{"name": "extract_page_content", "description": "extract", "meta": {"action": "extract_content"}}]
    mock_sdk.kernel.sessions = {
        "s_ext": {"capabilities": _capabilities_from_tools(jit_tools), "enclave": mock.Mock(page=mock_page)}
    }
    
    adapter = MCPAdapter(mock_sdk)
    resp = await adapter.call_tool("s_ext", "extract_page_content", {})
    assert resp["isError"] is False
    assert "Clean LLM text" in resp["content"][0]["text"]
    assert mock_page.evaluate.call_count == 1

@pytest.mark.asyncio
async def test_antigravity_adapter_extract_content_action():
    mock_sdk = _make_mock_sdk()
    mock_page = MockPage()
    mock_page.evaluate = mock.AsyncMock(return_value="Clean LLM text AG")
    mock_sdk.refresh_schemas = mock.AsyncMock()
    
    jit_tools = [{"name": "extract_page_content", "description": "extract", "meta": {"action": "extract_content"}}]
    mock_sdk.kernel.sessions = {
        "s_ag_ext": {"capabilities": _capabilities_from_tools(jit_tools), "enclave": mock.Mock(page=mock_page)}
    }
    
    adapter = AntiGravityAdapter(mock_sdk)
    resp = await adapter.execute_action("s_ag_ext", "extract_page_content", {})
    assert resp["success"] is True
    assert "Clean LLM text AG" in resp["content"]
