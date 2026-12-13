import pytest
import json
import asyncio
import unittest.mock as mock
from hydra_aci.mcp_server import StdioMCPServer
from hydra_aci.adapters.mcp import MCP_PROTOCOL_VERSION
from hydra_aci.kernel import SessionState
from hydra_aci.execution_context import HydraExecutionContext
from hydra_aci.side_effects import capability_fingerprint


def _stub_governed_navigation(sdk):
    sdk._execute_browser_navigation = mock.AsyncMock(
        return_value={"success": True}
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
async def test_mcp_server_initialize():
    server = StdioMCPServer()
    
    with mock.patch("builtins.print") as mock_print:
        await server.process_message(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))
        
        mock_print.assert_called_once()
        output = mock_print.call_args[0][0]
        res = json.loads(output)
        
        assert res["jsonrpc"] == "2.0"
        assert res["id"] == 1
        # MCP spec: top-level "protocolVersion" (not "mcpVersion"),
        # server identity in nested "serverInfo" object.
        assert res["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
        assert res["result"]["serverInfo"]["name"] == "project-hydra-mcp"
        assert res["result"]["capabilities"]["tools"]["listChanged"] is True

@pytest.mark.asyncio
async def test_mcp_server_navigate_flow():
    server = StdioMCPServer()
    _stub_governed_navigation(server.sdk)
    
    with mock.patch("builtins.print") as mock_print, \
         mock.patch.object(server.sdk.kernel, "create_session"), \
         mock.patch("uuid.uuid4", return_value="mock-mcp-session"):
         
        # Mock session & enclave
        mock_page = mock.AsyncMock()
        session_mock = {
            "session_id": "mock-mcp-session",
            "target": "example.com",
            "goal": "MCP Driven",
            "state": SessionState.INIT,
            "history": [],
            "enclave": mock.AsyncMock(),
        }
        session_mock["enclave"].page = mock_page
        
        # We must populate the session manually for the test
        server.sdk.kernel.sessions["mock-mcp-session"] = session_mock
        
        # Mock SDK discovery/compile while preserving the MCP -> SDK navigate path.
        server.sdk.scout.scout = mock.AsyncMock(return_value={"api_found": False, "fallback_tools": []})
        async def mock_compile(session_id, domain, api_results):
                server.sdk.kernel.sessions[session_id]["_registry_seed_tools"] = [
                    {
                        "name": "mock_jit_tool",
                        "description": "Mock tool",
                        "parameters": {},
                        "meta": {"action": "extract_content"},
                    }
                ]
        server.sdk._compile = mock.AsyncMock(side_effect=mock_compile)
        
        # Call tools/list initially
        await server.process_message(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        output_list = json.loads(mock_print.call_args[0][0])
        # 17 original + 5 data verbs + 7 archive verbs, added for SDK/CLI/MCP parity.
        assert len(output_list["result"]["tools"]) == 29
        assert output_list["result"]["tools"][0]["name"] == "navigate"
        assert output_list["result"]["tools"][1]["name"] == "hydra_execute"
        mock_print.reset_mock()
        
        # Call navigate
        await server.process_message(json.dumps({
            "jsonrpc": "2.0", 
            "id": 3, 
            "method": "tools/call", 
            "params": {"name": "navigate", "arguments": {"target": "example.com"}}
        }))
        
        # It should print response, tool-list notification, and resource-list notification.
        assert mock_print.call_count == 3
        resp = json.loads(mock_print.call_args_list[0][0][0])
        notif = json.loads(mock_print.call_args_list[1][0][0])
        resource_notif = json.loads(mock_print.call_args_list[2][0][0])
        
        assert resp["id"] == 3
        assert "Successfully navigated" in resp["result"]["content"][0]["text"]
        
        assert notif["method"] == "notifications/tools/list_changed"
        assert resource_notif["method"] == "notifications/resources/list_changed"
        mock_print.reset_mock()
        
        # Call tools/list again, now we should see the mock JIT tool
        await server.process_message(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}))
        output_list2 = json.loads(mock_print.call_args[0][0])
        tools = output_list2["result"]["tools"]
        # 18 (17 static + 1 JIT) + 5 data verbs + 7 archive verbs, added for
        # SDK/CLI/MCP parity.
        assert len(tools) == 30
        assert tools[0]["name"] == "navigate"
        assert tools[1]["name"] == "hydra_execute"
        assert tools[-1]["name"] == "mock_jit_tool"


@pytest.mark.asyncio
async def test_mcp_server_tools_list_includes_hydra_execute_before_navigation():
    server = StdioMCPServer()

    with mock.patch("builtins.print") as mock_print:
        await server.process_message(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))

    output = json.loads(mock_print.call_args[0][0])
    tools = output["result"]["tools"]
    assert [tool["name"] for tool in tools] == [
        "navigate",
        "hydra_execute",
        "hydra_mount",
        "hydra_probe",
        "hydra_refresh",
        "hydra_call_tool",
        "hydra_inspect_session",
        "hydra_memory",
        "hydra_compile",
        "hydra_search_tools",
        "hydra_import_mcp",
        "hydra_auth_connect",
        "hydra_approve",
        "hydra_run",
        "hydra_open_preview",
        "hydra_preview_status",
        "hydra_close_preview",
        # Data verbs -- parity with the SDK and CLI (scrape/extract/crawl/map/
        # diff were SDK-only and unreachable over MCP). Added here deliberately:
        # this catalog is pinned exactly so a new tool cannot appear unnoticed.
        "hydra_scrape",
        "hydra_extract",
        "hydra_crawl",
        "hydra_map",
        "hydra_diff",
        # Archive verbs -- the permanent content archive (WATCH-12/13/15/16/17/42).
        # Same parity rule: an MCP client that cannot reach the archive has a
        # smaller Hydra than a Python caller.
        "hydra_archive_page",
        "hydra_pin_version",
        "hydra_changelog",
        "hydra_recall",
        "hydra_compare_pages",
        "hydra_watch_pages",
        "hydra_wayback",
    ]
    assert tools[1]["inputSchema"]["required"] == ["target", "goal"]


@pytest.mark.asyncio
async def test_mcp_server_hydra_execute_runs_before_navigation():
    server = StdioMCPServer()
    server.sdk.execute = mock.AsyncMock(return_value={"status": "completed", "trace": []})

    with mock.patch("builtins.print") as mock_print:
        await server.process_message(json.dumps({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "hydra_execute",
                "arguments": {
                    "target": "https://example.com",
                    "goal": "summarize the page",
                },
            },
        }))

    output = json.loads(mock_print.call_args[0][0])
    assert output["id"] == 7
    assert output["result"]["isError"] is False
    assert "completed" in output["result"]["content"][0]["text"]
    server.sdk.execute.assert_awaited_once_with(
        target="https://example.com",
        goal="summarize the page",
        credentials=None,
        mode="stealth",
    )


@pytest.mark.asyncio
async def test_mcp_server_streams_engine_messages_before_final_response():
    server = StdioMCPServer()
    release = asyncio.Event()

    class StreamingEngine:
        async def process_line(self, _line):
            raise AssertionError("stdio should stream process_request_stream")

        async def process_request_stream(self, _request):
            yield {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {"progressToken": "stdio-progress", "progress": 1},
            }
            await release.wait()
            yield {
                "jsonrpc": "2.0",
                "id": 10,
                "result": {"content": [{"type": "text", "text": "done"}]},
            }

    server.engine = StreamingEngine()

    with mock.patch("builtins.print") as mock_print:
        task = asyncio.create_task(
            server.process_message(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {
                            "_meta": {"progressToken": "stdio-progress"},
                            "name": "slow_extract",
                            "arguments": {},
                        },
                    }
                )
            )
        )
        await asyncio.sleep(0)

        assert mock_print.call_count == 1
        first = json.loads(mock_print.call_args_list[0][0][0])
        assert first["method"] == "notifications/progress"
        assert first["params"]["progressToken"] == "stdio-progress"

        release.set()
        await asyncio.wait_for(task, timeout=1)

    assert mock_print.call_count == 2
    final = json.loads(mock_print.call_args_list[1][0][0])
    assert final["id"] == 10
    assert final["result"]["content"][0]["text"] == "done"


@pytest.mark.asyncio
async def test_mcp_server_navigation_enables_control_primitives():
    server = StdioMCPServer()
    _stub_governed_navigation(server.sdk)
    server.default_session_id = "control-session"

    mock_page = mock.AsyncMock()
    mock_page.goto = mock.AsyncMock()
    mock_page.wait_for_load_state = mock.AsyncMock()
    session_mock = {
        "session_id": "control-session",
        "target": "https://example.com",
        "goal": "MCP Driven",
        "state": SessionState.INIT,
        "history": [],
        "enclave": mock.AsyncMock(),
    }
    session_mock["enclave"].page = mock_page
    server.sdk.kernel.sessions["control-session"] = session_mock
    server.sdk.scout.scout = mock.AsyncMock(return_value={"api_found": False, "fallback_tools": []})

    compile_tree_result = {
        "simplified": {"role": "Root", "name": "", "children": []},
        "fingerprint": "fp",
    }

    with mock.patch.object(server.sdk.compiler, "compile_tree", mock.AsyncMock(return_value=compile_tree_result)), \
         mock.patch.object(server.sdk.compiler, "to_markdown", return_value=""), \
         mock.patch.object(server.sdk.schema_engine, "compile_schema", return_value=[] ) as mock_compile:
        await server._handle_navigate("https://example.com")

    assert server.sdk.kernel.sessions["control-session"]["include_control_primitives"] is True
    assert mock_compile.call_args.kwargs["include_control_primitives"] is True


@pytest.mark.asyncio
async def test_mcp_server_navigate_uses_kernel_fsm():
    server = StdioMCPServer()
    _stub_governed_navigation(server.sdk)

    mock_page = mock.AsyncMock()
    session_mock = {
        "session_id": "mcp-fsm-session",
        "target": "example.com",
        "goal": "MCP Driven",
        "state": SessionState.INIT,
        "history": [],
        "enclave": mock.AsyncMock(),
    }
    session_mock["enclave"].page = mock_page
    server.sdk.kernel.sessions["mcp-fsm-session"] = session_mock
    server.sdk.refresh_schemas = mock.AsyncMock()
    server.sdk.scout.scout = mock.AsyncMock(return_value={"api_found": False, "fallback_tools": []})
    server.sdk._compile = mock.AsyncMock()

    with mock.patch.object(server.sdk.kernel, "create_session", mock.AsyncMock()), \
         mock.patch("uuid.uuid4", return_value="mcp-fsm-session"):
        await server._handle_navigate("example.com")

    assert server.sdk.kernel.sessions["mcp-fsm-session"]["state"] == SessionState.EXECUTING


@pytest.mark.asyncio
async def test_mcp_server_navigate_includes_scout_api_tools():
    server = StdioMCPServer()
    _stub_governed_navigation(server.sdk)
    api_tool = {
        "name": "api_list_products",
        "description": "List products through the discovered API",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {"action": "api_call", "method": "GET", "url": "https://example.com/api/products"},
    }

    mock_page = mock.AsyncMock()
    session_mock = {
        "session_id": "mcp-api-session",
        "target": "example.com",
        "goal": "MCP Driven",
        "state": SessionState.INIT,
        "history": [],
        "enclave": mock.AsyncMock(),
    }
    session_mock["enclave"].page = mock_page
    server.sdk.kernel.sessions["mcp-api-session"] = session_mock
    server.sdk.refresh_schemas = mock.AsyncMock()
    server.sdk.scout.scout = mock.AsyncMock(
        return_value={"api_found": True, "fallback_tools": [api_tool]}
    )

    async def mock_compile(session_id, domain, api_results):
        assert domain == "example.com"
        assert api_results["fallback_tools"] == [api_tool]
        server.sdk.kernel.sessions[session_id]["_registry_seed_tools"] = list(api_results["fallback_tools"])

    server.sdk._compile = mock.AsyncMock(side_effect=mock_compile)

    with mock.patch.object(server.sdk.kernel, "create_session", mock.AsyncMock()), \
         mock.patch("uuid.uuid4", return_value="mcp-api-session"):
        await server._handle_navigate("example.com")

    with mock.patch("builtins.print") as mock_print:
        await server.process_message(json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}))

    output = json.loads(mock_print.call_args[0][0])
    tool_names = [tool["name"] for tool in output["result"]["tools"]]
    assert tool_names[:2] == ["navigate", "hydra_execute"]
    assert "hydra_mount" in tool_names
    assert "hydra_call_tool" in tool_names
    assert tool_names[-1] == "api_list_products"
    server.sdk.scout.scout.assert_awaited_once_with("https://example.com")


@pytest.mark.asyncio
async def test_mcp_dynamic_tool_updates_execution_context_checkpoints():
    server = StdioMCPServer()
    arguments = {"key": "Enter"}
    tool_meta = {"action": "press_key"}
    context = HydraExecutionContext(
        session_id="mcp-context-session",
        target="https://example.com",
        goal="MCP Driven",
    )
    mock_page = mock.AsyncMock()
    mock_page.keyboard.press = mock.AsyncMock()
    session_mock = {
        "session_id": "mcp-context-session",
        "target": "https://example.com",
        "goal": "MCP Driven",
        "state": SessionState.EXECUTING,
        "history": [],
        "execution_context": context,
        "enclave": mock.AsyncMock(),
        "capabilities": _capabilities_from_tools([
            {
                "name": "press_enter",
                "description": "Press Enter",
                "parameters": {
                    "type": "object",
                    "properties": {"key": {"type": "string"}},
                    "required": ["key"],
                },
                "meta": tool_meta,
            }
        ]),
    }
    session_mock["enclave"].page = mock_page
    server.sdk.kernel.sessions["mcp-context-session"] = session_mock
    server.sdk.router.detect_challenge = mock.AsyncMock(return_value=None)
    server.sdk.router.resolve_challenge = mock.AsyncMock(return_value=True)
    _page, governed_meta = server.adapter._resolve_tool(
        "mcp-context-session",
        "press_enter",
    )
    server.sdk.mutation_approvals.grant(
        "mcp-context-session",
        capability_fingerprint(governed_meta),
        arguments,
        ttl_seconds=30,
    )

    result = await server.adapter.call_tool(
        "mcp-context-session",
        "press_enter",
        arguments,
    )

    assert result["isError"] is False
    mock_page.keyboard.press.assert_awaited_once_with("Enter")
    metadata = context.to_metadata()
    assert metadata["route_selected"] == "press_key"
    assert metadata["head_checkpoints"]["H5"]["status"] == "enforced"
    assert metadata["head_checkpoints"]["H7"]["status"] == "post_action_clear"
