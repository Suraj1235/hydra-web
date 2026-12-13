import json
import asyncio
from unittest import mock

import pytest

from hydra_aci.kernel import SessionState
from hydra_aci.mcp_engine import RealtimeMCPEngine


def _session(session_id: str, target: str = "https://example.com"):
    enclave = mock.AsyncMock()
    enclave.page = mock.AsyncMock()
    return {
        "session_id": session_id,
        "target": target,
        "goal": "MCP Driven",
        "state": SessionState.INIT,
        "history": [],
        "enclave": enclave,
    }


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
async def test_realtime_mcp_engine_synthesizes_tools_without_destination_mcp():
    engine = RealtimeMCPEngine(session_id_factory=lambda: "ordinary-web-session")
    _stub_governed_navigation(engine.sdk)
    session = _session("ordinary-web-session")

    async def create_session(session_id, target, goal, mode):
        engine.sdk.kernel.sessions[session_id] = session
        return session

    async def compile_tools(session_id, domain, api_results):
        assert api_results == {"api_found": False, "fallback_tools": []}
        engine.sdk.kernel.sessions[session_id]["_registry_seed_tools"] = [
            {
                "name": "click_search",
                "description": "Click the search button synthesized from the page",
                "parameters": {"type": "object", "properties": {}, "required": []},
                "meta": {"action": "click"},
            }
        ]

    engine.sdk.kernel.create_session = mock.AsyncMock(side_effect=create_session)
    engine.sdk.scout.scout = mock.AsyncMock(
        return_value={"api_found": False, "fallback_tools": []}
    )
    engine.sdk._compile = mock.AsyncMock(side_effect=compile_tools)

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "navigate",
                "arguments": {"target": "https://example.com"},
            },
        }
    )

    assert [message.get("method") for message in messages] == [
        None,
        "notifications/tools/list_changed",
        "notifications/resources/list_changed",
    ]
    assert messages[0]["result"]["isError"] is False
    assert engine.default_session_id == "ordinary-web-session"

    tool_list = await engine.process_request(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    )
    tools = tool_list[0]["result"]["tools"]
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
        "click_search",
    ]
    assert engine.tool_catalog_revision == 1
    assert engine.poll_tool_catalog_events(after_revision=0)[0].reason == "navigate"


@pytest.mark.asyncio
async def test_realtime_mcp_engine_notifies_only_when_tool_catalog_changes():
    engine = RealtimeMCPEngine(session_id_factory=lambda: "stable-session")
    session = _session("stable-session")
    session["capabilities"] = _capabilities_from_tools([
        {
            "name": "extract_text",
            "description": "Extract visible text",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "meta": {"action": "extract_content"},
        }
    ])
    engine.default_session_id = "stable-session"
    engine.sdk.kernel.sessions["stable-session"] = session
    engine.sync_tool_catalog(reason="initial")
    engine.adapter.call_tool = mock.AsyncMock(
        return_value={"content": [{"type": "text", "text": "ok"}], "isError": False}
    )

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "extract_text", "arguments": {}},
        }
    )

    assert len(messages) == 1
    assert messages[0]["id"] == 3
    assert messages[0]["result"]["isError"] is False
    assert engine.tool_catalog_revision == 1


@pytest.mark.asyncio
async def test_realtime_mcp_engine_exposes_h8_memory_tool(tmp_path):
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    engine = RealtimeMCPEngine()
    engine.sdk.archive = KnowledgeArchive(db_path=str(tmp_path / "mcp-memory.db"))
    engine.sdk.archive.save_auth_pattern("shop.example", "login", {"fields": [{"role": "textbox"}]})

    tool_list = await engine.process_request(
        {"jsonrpc": "2.0", "id": 30, "method": "tools/list"}
    )
    assert "hydra_memory" in [tool["name"] for tool in tool_list[0]["result"]["tools"]]

    stats_messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 31,
            "method": "tools/call",
            "params": {
                "name": "hydra_memory",
                "arguments": {"action": "stats", "domain": "shop.example"},
            },
        }
    )
    stats_payload = json.loads(stats_messages[0]["result"]["content"][0]["text"])
    assert stats_payload["stats"]["auth_patterns"] == 1

    export_messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 32,
            "method": "tools/call",
            "params": {
                "name": "hydra_memory",
                "arguments": {"action": "export", "domain": "shop.example"},
            },
        }
    )
    export_payload = json.loads(export_messages[0]["result"]["content"][0]["text"])
    assert export_payload["bundle"]["domain"] == "shop.example"
    assert "HYDRA_CANARY_SECRET" not in json.dumps(export_payload)

    forget_messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 33,
            "method": "tools/call",
            "params": {
                "name": "hydra_memory",
                "arguments": {"action": "forget", "domain": "shop.example"},
            },
        }
    )
    forget_payload = json.loads(forget_messages[0]["result"]["content"][0]["text"])
    assert forget_payload["stats"]["auth_patterns"] == 0


@pytest.mark.asyncio
async def test_realtime_mcp_engine_notifies_resources_when_dynamic_tool_catalog_changes():
    engine = RealtimeMCPEngine()
    session = _session("changing-catalog-session")
    initial_tools = [
        {
            "name": "reveal_more_tools",
            "description": "Reveal more page tools",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "meta": {"action": "click"},
        }
    ]
    # Seed both shapes: "capabilities" feeds BaseAdapter._session_registry's
    # pre-registry fallback (used by sync_tool_catalog below), while
    # "_registry_seed_tools" is what HydraSDK._sync_session_capabilities
    # reads once mutate_catalog triggers a real registry rebuild.
    session["capabilities"] = _capabilities_from_tools(initial_tools)
    session["_registry_seed_tools"] = list(initial_tools)
    engine.default_session_id = "changing-catalog-session"
    engine.sdk.kernel.sessions["changing-catalog-session"] = session
    engine.sync_tool_catalog(reason="initial")
    engine.sync_resource_catalog(reason="initial")

    async def mutate_catalog(_session_id, _tool_name, _arguments):
        session["_registry_seed_tools"].append(
            {
                "name": "newly_revealed_tool",
                "description": "Newly revealed page tool",
                "parameters": {"type": "object", "properties": {}, "required": []},
                "meta": {"action": "extract_content"},
            }
        )
        engine.sdk._sync_session_capabilities("changing-catalog-session")
        return {"content": [{"type": "text", "text": "revealed"}], "isError": False}

    engine.adapter.call_tool = mock.AsyncMock(side_effect=mutate_catalog)

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "catalog-changing-tool",
            "method": "tools/call",
            "params": {"name": "reveal_more_tools", "arguments": {}},
        }
    )

    assert [message.get("method") for message in messages] == [
        None,
        "notifications/tools/list_changed",
        "notifications/resources/list_changed",
    ]


@pytest.mark.asyncio
async def test_realtime_mcp_engine_process_line_returns_ordered_jsonrpc_messages():
    engine = RealtimeMCPEngine()

    lines = await engine.process_line(
        json.dumps({"jsonrpc": "2.0", "id": 9, "method": "initialize"})
    )

    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["id"] == 9
    assert payload["result"]["capabilities"]["tools"]["listChanged"] is True
    assert payload["result"]["capabilities"]["resources"]["listChanged"] is True
    assert payload["result"]["capabilities"]["resources"]["subscribe"] is True
    assert payload["result"]["capabilities"]["prompts"]["listChanged"] is False


@pytest.mark.asyncio
async def test_realtime_mcp_engine_defaults_to_latest_protocol_version():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {"jsonrpc": "2.0", "id": 10, "method": "initialize"}
    )

    assert messages[0]["result"]["protocolVersion"] == "2025-11-25"
    assert engine.protocol_version == "2025-11-25"


@pytest.mark.asyncio
async def test_realtime_mcp_engine_negotiates_supported_client_protocol_version():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        }
    )

    assert messages[0]["result"]["protocolVersion"] == "2025-03-26"
    assert engine.protocol_version == "2025-03-26"
    assert messages[0]["result"]["capabilities"]["logging"] == {}
    assert messages[0]["result"]["capabilities"]["resources"]["listChanged"] is True
    assert messages[0]["result"]["capabilities"]["resources"]["subscribe"] is True
    assert messages[0]["result"]["capabilities"]["prompts"]["listChanged"] is False


@pytest.mark.asyncio
async def test_realtime_mcp_engine_lists_hydra_prompts():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {"jsonrpc": "2.0", "id": "prompts-list", "method": "prompts/list"}
    )

    prompts = messages[0]["result"]["prompts"]
    assert [prompt["name"] for prompt in prompts] == [
        "hydra_execute_web_task",
        "hydra_mount_web_session",
        "hydra_inspect_current_session",
    ]
    assert prompts[0]["arguments"] == [
        {
            "name": "target",
            "description": "URL or domain for Hydra to operate on.",
            "required": True,
        },
        {
            "name": "goal",
            "description": "Task Hydra should accomplish on the target.",
            "required": True,
        },
    ]


@pytest.mark.asyncio
async def test_realtime_mcp_engine_gets_execute_web_task_prompt():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "get-execute-prompt",
            "method": "prompts/get",
            "params": {
                "name": "hydra_execute_web_task",
                "arguments": {
                    "target": "https://example.com/pricing",
                    "goal": "find enterprise pricing",
                },
            },
        }
    )

    result = messages[0]["result"]
    assert result["description"] == "Run a one-shot HYDRA web task."
    assert len(result["messages"]) == 1
    message = result["messages"][0]
    assert message["role"] == "user"
    text = message["content"]["text"]
    assert "hydra_execute" in text
    assert "https://example.com/pricing" in text
    assert "find enterprise pricing" in text
    assert "Prefer API/MCP/app-data routes before browser fallback" in text


@pytest.mark.asyncio
async def test_realtime_mcp_engine_gets_session_inspection_prompt_with_resources():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "get-inspect-prompt",
            "method": "prompts/get",
            "params": {
                "name": "hydra_inspect_current_session",
                "arguments": {},
            },
        }
    )

    text = messages[0]["result"]["messages"][0]["content"]["text"]
    assert "resources/list" in text
    assert "hydra://session/current/tools" in text
    assert "resources/subscribe" in text
    assert "tools/list" in text


@pytest.mark.asyncio
async def test_realtime_mcp_engine_rejects_unknown_prompt():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "unknown-prompt",
            "method": "prompts/get",
            "params": {"name": "not_a_hydra_prompt"},
        }
    )

    assert messages == [
        {
            "jsonrpc": "2.0",
            "id": "unknown-prompt",
            "error": {
                "code": -32602,
                "message": "Unknown prompt",
                "data": {"name": "not_a_hydra_prompt"},
            },
        }
    ]


@pytest.mark.asyncio
async def test_realtime_mcp_engine_subscribes_to_resource_updates():
    engine = RealtimeMCPEngine(session_id_factory=lambda: "subscribed-session")
    _stub_governed_navigation(engine.sdk)
    subscribe = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "subscribe-capabilities",
            "method": "resources/subscribe",
            "params": {"uri": "hydra://hydra/capabilities"},
        }
    )
    assert subscribe == [
        {"jsonrpc": "2.0", "id": "subscribe-capabilities", "result": {}}
    ]

    async def create_session(session_id, target, goal, mode):
        session = _session(session_id, target=target)
        engine.sdk.kernel.sessions[session_id] = session
        return session

    async def compile_tools(session_id, domain, api_results):
        engine.sdk.kernel.sessions[session_id]["_registry_seed_tools"] = [
            {
                "name": "extract_title",
                "description": "Extract title",
                "parameters": {"type": "object", "properties": {}, "required": []},
                "meta": {"action": "extract_content"},
            }
        ]

    engine.sdk.kernel.create_session = mock.AsyncMock(side_effect=create_session)
    engine.sdk.scout.scout = mock.AsyncMock(
        return_value={"api_found": False, "fallback_tools": []}
    )
    engine.sdk._compile = mock.AsyncMock(side_effect=compile_tools)

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "navigate-after-subscribe",
            "method": "tools/call",
            "params": {
                "name": "navigate",
                "arguments": {"target": "https://example.com"},
            },
        }
    )

    assert [message.get("method") for message in messages] == [
        None,
        "notifications/tools/list_changed",
        "notifications/resources/list_changed",
        "notifications/resources/updated",
    ]
    assert messages[-1]["params"]["uri"] == "hydra://hydra/capabilities"


@pytest.mark.asyncio
async def test_realtime_mcp_engine_unsubscribe_suppresses_resource_updates():
    engine = RealtimeMCPEngine(session_id_factory=lambda: "unsubscribed-session")
    _stub_governed_navigation(engine.sdk)
    await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "subscribe-capabilities",
            "method": "resources/subscribe",
            "params": {"uri": "hydra://hydra/capabilities"},
        }
    )
    unsubscribe = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "unsubscribe-capabilities",
            "method": "resources/unsubscribe",
            "params": {"uri": "hydra://hydra/capabilities"},
        }
    )
    assert unsubscribe == [
        {"jsonrpc": "2.0", "id": "unsubscribe-capabilities", "result": {}}
    ]

    async def create_session(session_id, target, goal, mode):
        session = _session(session_id, target=target)
        engine.sdk.kernel.sessions[session_id] = session
        return session

    engine.sdk.kernel.create_session = mock.AsyncMock(side_effect=create_session)
    engine.sdk.scout.scout = mock.AsyncMock(
        return_value={"api_found": False, "fallback_tools": []}
    )
    engine.sdk._compile = mock.AsyncMock()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "navigate-after-unsubscribe",
            "method": "tools/call",
            "params": {
                "name": "navigate",
                "arguments": {"target": "https://example.com"},
            },
        }
    )

    assert "notifications/resources/updated" not in [
        message.get("method") for message in messages
    ]


@pytest.mark.asyncio
async def test_realtime_mcp_engine_rejects_subscribe_for_missing_resource():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "subscribe-missing",
            "method": "resources/subscribe",
            "params": {"uri": "hydra://session/current/tools"},
        }
    )

    assert messages == [
        {
            "jsonrpc": "2.0",
            "id": "subscribe-missing",
            "error": {
                "code": -32002,
                "message": "Resource not found",
                "data": {"uri": "hydra://session/current/tools"},
            },
        }
    ]


@pytest.mark.asyncio
async def test_realtime_mcp_engine_lists_and_reads_static_resources_before_navigation():
    engine = RealtimeMCPEngine()

    resource_list = await engine.process_request(
        {"jsonrpc": "2.0", "id": "resources-before-nav", "method": "resources/list"}
    )

    resources = resource_list[0]["result"]["resources"]
    assert [resource["uri"] for resource in resources] == [
        "hydra://hydra/capabilities",
        "hydra://hydra/tools/static",
        "ui://hydra/session-preview.html",
    ]
    assert [resource["mimeType"] for resource in resources] == [
        "application/json",
        "application/json",
        "text/html;profile=mcp-app",
    ]

    read = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "read-static-tools",
            "method": "resources/read",
            "params": {"uri": "hydra://hydra/tools/static"},
        }
    )

    content = read[0]["result"]["contents"][0]
    assert content["uri"] == "hydra://hydra/tools/static"
    assert content["mimeType"] == "application/json"
    payload = json.loads(content["text"])
    assert [tool["name"] for tool in payload["tools"]] == [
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


@pytest.mark.asyncio
async def test_realtime_mcp_engine_exposes_session_tool_resources_after_navigation():
    engine = RealtimeMCPEngine(session_id_factory=lambda: "resource-session")
    _stub_governed_navigation(engine.sdk)

    async def create_session(session_id, target, goal, mode):
        session = _session(session_id, target=target)
        engine.sdk.kernel.sessions[session_id] = session
        return session

    async def compile_tools(session_id, domain, api_results):
        engine.sdk.kernel.sessions[session_id]["_registry_seed_tools"] = [
            {
                "name": "extract_price",
                "description": "Extract product price from the page",
                "parameters": {
                    "type": "object",
                    "properties": {"currency": {"type": "string"}},
                    "required": [],
                },
                "meta": {"action": "extract_content"},
            }
        ]

    engine.sdk.kernel.create_session = mock.AsyncMock(side_effect=create_session)
    engine.sdk.scout.scout = mock.AsyncMock(
        return_value={"api_found": False, "fallback_tools": []}
    )
    engine.sdk._compile = mock.AsyncMock(side_effect=compile_tools)

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "navigate-with-resources",
            "method": "tools/call",
            "params": {
                "name": "navigate",
                "arguments": {
                    "target": "https://example.com/product?token=super-secret-token"
                },
            },
        }
    )

    assert [message.get("method") for message in messages] == [
        None,
        "notifications/tools/list_changed",
        "notifications/resources/list_changed",
    ]

    resource_list = await engine.process_request(
        {"jsonrpc": "2.0", "id": "resources-after-nav", "method": "resources/list"}
    )
    resources = resource_list[0]["result"]["resources"]
    resource_uris = [resource["uri"] for resource in resources]
    assert "hydra://session/current" in resource_uris
    assert "hydra://session/current/tools" in resource_uris
    assert "hydra://session/current/capabilities" in resource_uris
    assert "hydra://session/current/route-plan" in resource_uris
    assert "hydra://session/current/tools/extract_price" in resource_uris
    assert "hydra://session/current/tool-catalog-events" in resource_uris

    session_read = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "read-session-resource",
            "method": "resources/read",
            "params": {"uri": "hydra://session/current"},
        }
    )
    session_payload = json.loads(session_read[0]["result"]["contents"][0]["text"])
    wire = json.dumps(session_payload, default=str)
    assert session_payload["session_id"] == "resource-session"
    assert session_payload["target"]["origin"] == "https://example.com"
    assert session_payload["dynamic_tool_count"] == 1
    assert "super-secret-token" not in wire
    assert "product?token" not in wire

    tool_read = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "read-tool-resource",
            "method": "resources/read",
            "params": {"uri": "hydra://session/current/tools/extract_price"},
        }
    )
    tool_payload = json.loads(tool_read[0]["result"]["contents"][0]["text"])
    assert tool_payload["name"] == "extract_price"
    assert tool_payload["inputSchema"]["properties"]["currency"]["type"] == "string"


@pytest.mark.asyncio
async def test_realtime_mcp_engine_mounts_site_as_capability_workspace():
    engine = RealtimeMCPEngine()

    async def fake_mount(target, goal="explore", credentials=None, **_kwargs):
        assert target == "https://example.com/app"
        assert goal == "find products"
        assert credentials is None
        session = _session("mounted-capability-session", target=target)
        session["jit_tools"] = [
            {
                "name": "listProducts",
                "description": "List products",
                "parameters": {"type": "object", "properties": {}, "required": []},
                "meta": {"action": "api_call", "method": "GET", "url": "https://example.com/api/products"},
            }
        ]
        session["capabilities"] = [
            {
                "id": "cap_list",
                "name": "example__listProducts",
                "tool_name": "listProducts",
                "source_type": "api",
                "side_effect": "read",
                "input_schema": {"type": "object", "properties": {}, "required": []},
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://example.com/api/products",
                },
            }
        ]
        session["route_plan"] = {"route": session["capabilities"][0]}
        engine.sdk.kernel.sessions["mounted-capability-session"] = session
        return {
            "session_id": "mounted-capability-session",
            "status": "mounted",
            "tools": session["jit_tools"],
            "capabilities": session["capabilities"],
            "route_plan": session["route_plan"],
            "browser_launched": False,
            "execution_context": {"route_selected": "api_call"},
        }

    engine.sdk.mount = fake_mount

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "mount-site",
            "method": "tools/call",
            "params": {
                "name": "hydra_mount",
                "arguments": {
                    "target": "https://example.com/app",
                    "goal": "find products",
                },
            },
        }
    )

    assert messages[0]["id"] == "mount-site"
    assert messages[0]["result"]["isError"] is False
    assert messages[1]["method"] == "notifications/tools/list_changed"
    assert engine.default_session_id == "mounted-capability-session"

    capabilities = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "read-capabilities",
            "method": "resources/read",
            "params": {"uri": "hydra://session/current/capabilities"},
        }
    )
    payload = json.loads(capabilities[0]["result"]["contents"][0]["text"])
    assert payload["capabilities"][0]["capability_id"].startswith("cap_")
    assert payload["capabilities"][0]["name"] == "listProducts"


@pytest.mark.asyncio
async def test_realtime_mcp_engine_probes_site_as_capability_workspace():
    engine = RealtimeMCPEngine()

    async def fake_probe(target, goal="probe capabilities", credentials=None, **_kwargs):
        assert target == "https://example.com/app"
        assert goal == "find invoices"
        assert credentials == {"access_token": "secret-token"}
        session = _session("probed-capability-session", target=target)
        session["jit_tools"] = [
                {
                    "name": "xhrListInvoices",
                    "description": "List invoices",
                    "parameters": {"type": "object", "properties": {}, "required": []},
                    "meta": {
                        "action": "api_call",
                        "method": "GET",
                        "url": "https://example.com/api/invoices",
                    },
                }
        ]
        observed = {
            "id": "cap_xhr_invoices",
            "name": "example__xhrListInvoices",
            "tool_name": "xhrListInvoices",
            "source_type": "observed_xhr",
            "side_effect": "read",
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "meta": {
                "action": "api_call",
                "method": "GET",
                "url": "https://example.com/api/invoices",
            },
        }
        browser = {
            "id": "cap_click_invoice_tab",
            "name": "example__clickInvoiceTab",
            "tool_name": "clickInvoiceTab",
            "source_type": "browser_dom",
            "side_effect": "browser_mutation",
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "meta": {
                "action": "click",
                "role": "tab",
                "target_name": "Invoice Tab",
            },
        }
        session["capabilities"] = [observed, browser]
        session["route_plan"] = {"route": observed}
        engine.sdk.kernel.sessions["probed-capability-session"] = session
        return {
            "session_id": "probed-capability-session",
            "status": "probed",
            "tools": session["jit_tools"],
            "capabilities": session["capabilities"],
            "route_plan": session["route_plan"],
            "direct_capabilities": [observed],
            "browser_action_capabilities": [browser],
            "probe_summary": {
                "direct_capability_count": 1,
                "browser_action_capability_count": 1,
                "structured_source_counts": {"observed_xhr": 1},
                "preferred_route_source_type": "observed_xhr",
                "preferred_route_tool": "xhrListInvoices",
                "browser_launched": True,
                "fallback_reason": None,
            },
            "browser_launched": True,
            "execution_context": {"route_selected": "browser_control"},
        }

    engine.sdk.probe = fake_probe

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "probe-site",
            "method": "tools/call",
            "params": {
                "name": "hydra_probe",
                "arguments": {
                    "target": "https://example.com/app",
                    "goal": "find invoices",
                    "credentials": {"access_token": "secret-token"},
                },
            },
        }
    )

    assert messages[0]["id"] == "probe-site"
    assert messages[0]["result"]["isError"] is False
    assert messages[1]["method"] == "notifications/tools/list_changed"
    assert engine.default_session_id == "probed-capability-session"
    payload = json.loads(messages[0]["result"]["content"][0]["text"])
    assert payload["status"] == "probed"
    assert payload["probe_summary"]["preferred_route_source_type"] == "observed_xhr"
    assert payload["direct_capabilities"][0]["id"] == "cap_xhr_invoices"
    assert "secret-token" not in json.dumps(payload, default=str)


@pytest.mark.asyncio
async def test_realtime_mcp_engine_calls_canonical_capability_tool():
    engine = RealtimeMCPEngine()
    session = _session("call-mounted-session")
    session["capabilities"] = [{"id": "cap_extract", "tool_name": "extract_text"}]
    session["route_plan"] = {"route": session["capabilities"][0]}
    engine.default_session_id = "call-mounted-session"
    engine.sdk.kernel.sessions["call-mounted-session"] = session
    calls = []

    async def fake_call_tool(session_id, tool_name, arguments):
        calls.append((session_id, tool_name, arguments))
        return {
            "session_id": session_id,
            "tool_name": "extract_text",
            "requested_tool": tool_name,
            "result": {"content": [{"type": "text", "text": "page text"}], "isError": False},
            "capabilities": session["capabilities"],
            "route_plan": session["route_plan"],
        }

    engine.sdk.call_tool = fake_call_tool

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "call-capability",
            "method": "tools/call",
            "params": {
                "name": "hydra_call_tool",
                "arguments": {
                    "tool_name": "cap_extract",
                    "arguments": {"format": "markdown"},
                },
            },
        }
    )

    assert calls == [("call-mounted-session", "cap_extract", {"format": "markdown"})]
    assert messages[0]["result"]["isError"] is False
    payload = json.loads(messages[0]["result"]["content"][0]["text"])
    assert payload["requested_tool"] == "cap_extract"


@pytest.mark.asyncio
async def test_realtime_mcp_engine_inspects_mounted_session():
    engine = RealtimeMCPEngine()
    session = _session("inspect-session", target="https://example.com")
    session["capabilities"] = [
        {
            "id": "cap_a",
            "tool_name": "extract",
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "meta": {"action": "extract_content"},
        }
    ]
    session["jit_tools"] = [
        {
            "name": "extract",
            "description": "Extract content",
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "extract_content"},
        }
    ]
    session["route_plan"] = {"route": session["capabilities"][0]}
    engine.default_session_id = "inspect-session"
    engine.sdk.kernel.sessions["inspect-session"] = session

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "inspect-session",
            "method": "tools/call",
            "params": {"name": "hydra_inspect_session", "arguments": {}},
        }
    )

    payload = json.loads(messages[0]["result"]["content"][0]["text"])
    assert payload["session"]["session_id"] == "inspect-session"
    assert payload["capabilities"][0]["capability_id"].startswith("cap_")
    assert payload["route_plan"]["route"]["tool_name"] == "extract"


@pytest.mark.asyncio
async def test_realtime_mcp_engine_returns_resource_not_found_for_unknown_uri():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "missing-resource",
            "method": "resources/read",
            "params": {"uri": "hydra://session/current"},
        }
    )

    assert messages == [
        {
            "jsonrpc": "2.0",
            "id": "missing-resource",
            "error": {
                "code": -32002,
                "message": "Resource not found",
                "data": {"uri": "hydra://session/current"},
            },
        }
    ]


@pytest.mark.asyncio
async def test_realtime_mcp_engine_responds_to_ping_with_empty_result():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {"jsonrpc": "2.0", "id": "keepalive-1", "method": "ping"}
    )

    assert messages == [{"jsonrpc": "2.0", "id": "keepalive-1", "result": {}}]


@pytest.mark.asyncio
async def test_realtime_mcp_engine_sets_logging_level():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "set-log-level",
            "method": "logging/setLevel",
            "params": {"level": "info"},
        }
    )

    assert messages == [{"jsonrpc": "2.0", "id": "set-log-level", "result": {}}]


@pytest.mark.asyncio
async def test_realtime_mcp_engine_rejects_unknown_logging_level():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "bad-log-level",
            "method": "logging/setLevel",
            "params": {"level": "verbose"},
        }
    )

    assert messages == [
        {
            "jsonrpc": "2.0",
            "id": "bad-log-level",
            "error": {"code": -32602, "message": "Unsupported logging level"},
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "expected_text"),
    [
        ({}, "Error: Missing required parameter: name"),
        ({"name": "", "arguments": {}}, "Error: Tool name must be a non-empty string."),
        ({"name": 42, "arguments": {}}, "Error: Tool name must be a non-empty string."),
        (
            {"name": "extract_text", "arguments": []},
            "Error: Tool arguments must be an object.",
        ),
    ],
)
async def test_realtime_mcp_engine_rejects_malformed_tool_calls(
    params, expected_text
):
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "bad-tool-call",
            "method": "tools/call",
            "params": params,
        }
    )

    assert len(messages) == 1
    assert messages[0]["result"]["isError"] is True
    assert messages[0]["result"]["content"][0]["text"] == expected_text


@pytest.mark.asyncio
async def test_realtime_mcp_engine_requires_navigation_for_dynamic_tools():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "dynamic-before-navigate",
            "method": "tools/call",
            "params": {"name": "extract_text", "arguments": {}},
        }
    )

    assert messages[0]["result"]["isError"] is True
    assert (
        messages[0]["result"]["content"][0]["text"]
        == "Error: You must call 'navigate' first."
    )


@pytest.mark.asyncio
async def test_realtime_mcp_engine_cancels_inflight_tool_call_without_response():
    engine = RealtimeMCPEngine()
    session = _session("cancellable-session")
    session["jit_tools"] = [
        {
            "name": "slow_extract",
            "description": "Long-running extraction",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "meta": {"action": "extract_content"},
        }
    ]
    engine.default_session_id = "cancellable-session"
    engine.sdk.kernel.sessions["cancellable-session"] = session
    engine.sync_tool_catalog(reason="initial")

    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_call(_session_id, _tool_name, _arguments):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    engine.adapter.call_tool = mock.AsyncMock(side_effect=slow_call)

    call_task = asyncio.create_task(
        engine.process_request(
            {
                "jsonrpc": "2.0",
                "id": "slow-request",
                "method": "tools/call",
                "params": {"name": "slow_extract", "arguments": {}},
            }
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1)

    cancel_messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {
                "requestId": "slow-request",
                "reason": "client moved to a better route",
            },
        }
    )

    assert cancel_messages == []
    assert await asyncio.wait_for(call_task, timeout=1) == []
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_realtime_mcp_engine_streams_progress_before_tool_result():
    engine = RealtimeMCPEngine()
    session = _session("progress-session")
    session["jit_tools"] = [
        {
            "name": "slow_extract",
            "description": "Long-running extraction",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "meta": {"action": "extract_content"},
        }
    ]
    engine.default_session_id = "progress-session"
    engine.sdk.kernel.sessions["progress-session"] = session
    engine.sync_tool_catalog(reason="initial")

    release = asyncio.Event()

    async def slow_call(_session_id, _tool_name, _arguments):
        await release.wait()
        return {
            "content": [{"type": "text", "text": "done"}],
            "isError": False,
        }

    engine.adapter.call_tool = mock.AsyncMock(side_effect=slow_call)

    stream = engine.process_request_stream(
        {
            "jsonrpc": "2.0",
            "id": "progress-request",
            "method": "tools/call",
            "params": {
                "_meta": {"progressToken": "progress-token-1"},
                "name": "slow_extract",
                "arguments": {},
            },
        }
    )

    first = await asyncio.wait_for(anext(stream), timeout=1)
    assert first == {
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {
            "progressToken": "progress-token-1",
            "progress": 1,
            "total": 100,
            "message": "Hydra started tool call: slow_extract",
        },
    }

    release.set()
    remaining = [message async for message in stream]

    assert remaining == [
        {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {
                "progressToken": "progress-token-1",
                "progress": 100,
                "total": 100,
                "message": "Hydra completed tool call: slow_extract",
            },
        },
        {
            "jsonrpc": "2.0",
            "id": "progress-request",
                "result": {
                    "content": [{"type": "text", "text": "done"}],
                    "isError": False,
                    "structuredContent": {"ok": True},
                },
        },
    ]


@pytest.mark.asyncio
async def test_realtime_mcp_engine_streams_execution_context_progress_before_result():
    engine = RealtimeMCPEngine()

    async def fake_execute(
        *,
        target,
        goal,
        credentials=None,
        mode="stealth",
        progress_callback=None,
    ):
        assert target == "https://example.com"
        assert goal == "summarize"
        assert credentials is None
        assert mode == "stealth"
        assert progress_callback is not None
        progress_callback({
            "sequence": 1,
            "type": "state",
            "session_id": "oneshot-1",
            "state": "scout",
        })
        await asyncio.sleep(0)
        progress_callback({
            "sequence": 2,
            "type": "head",
            "session_id": "oneshot-1",
            "head": "H1",
            "status": "api_surface_found",
        })
        await asyncio.sleep(0)
        progress_callback({
            "sequence": 3,
            "type": "route",
            "session_id": "oneshot-1",
            "route": "api_call",
            "reason": "structured surface matched",
        })
        await asyncio.sleep(0)
        return {
            "status": "completed (api-first)",
            "execution_context": {"session_id": "oneshot-1"},
        }

    engine.sdk.execute = fake_execute

    messages = [
        message
        async for message in engine.process_request_stream(
            {
                "jsonrpc": "2.0",
                "id": "context-progress",
                "method": "tools/call",
                "params": {
                    "_meta": {"progressToken": "context-token"},
                    "name": "hydra_execute",
                    "arguments": {
                        "target": "https://example.com",
                        "goal": "summarize",
                    },
                },
            }
        )
    ]

    progress_messages = [
        message for message in messages
        if message.get("method") == "notifications/progress"
    ]
    assert [message["params"]["progress"] for message in progress_messages] == [
        1,
        15,
        20,
        70,
        100,
    ]
    assert progress_messages[1]["params"]["message"] == "Hydra phase: scout"
    assert progress_messages[2]["params"]["message"] == "Hydra H1: api_surface_found"
    assert progress_messages[3]["params"]["message"] == "Hydra route selected: api_call"
    assert messages[-1]["id"] == "context-progress"
    assert messages[-1]["result"]["isError"] is False


@pytest.mark.asyncio
async def test_realtime_mcp_engine_streams_redaction_safe_log_messages_when_enabled():
    engine = RealtimeMCPEngine()
    session = _session("logging-session")
    session["capabilities"] = _capabilities_from_tools([
        {
            "name": "submit_secret",
            "description": "Submit a form",
            "parameters": {
                "type": "object",
                "properties": {
                    "password": {"type": "string"},
                    "token": {"type": "string"},
                },
                "required": [],
            },
            "meta": {"action": "type"},
        }
    ])
    engine.default_session_id = "logging-session"
    engine.sdk.kernel.sessions["logging-session"] = session
    engine.sync_tool_catalog(reason="initial")
    engine.adapter.call_tool = mock.AsyncMock(
        return_value={"content": [{"type": "text", "text": "ok"}], "isError": False}
    )
    await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": "set-log-level",
            "method": "logging/setLevel",
            "params": {"level": "info"},
        }
    )

    messages = [
        message
        async for message in engine.process_request_stream(
            {
                "jsonrpc": "2.0",
                "id": "log-request",
                "method": "tools/call",
                "params": {
                    "name": "submit_secret",
                    "arguments": {
                        "password": "super-secret-password",
                        "token": "secret-token",
                    },
                },
            }
        )
    ]

    assert messages[0]["method"] == "notifications/message"
    assert messages[0]["params"]["level"] == "info"
    assert messages[0]["params"]["logger"] == "hydra_aci.mcp_engine"
    assert messages[0]["params"]["data"] == {
        "event": "tool_call_started",
        "request_id": "log-request",
        "session_id": "logging-session",
        "tool": "submit_secret",
        "tool_catalog_revision": 1,
    }
    assert messages[1]["method"] == "notifications/message"
    assert messages[1]["params"]["data"]["event"] == "tool_call_completed"
    assert messages[-1]["id"] == "log-request"
    wire = json.dumps(messages, default=str)
    assert "super-secret-password" not in wire


# Task 11 Wave 2: explicit engine-level multi-session registry.
# ``hydra_mount``/``hydra_probe`` accept an optional ``session`` key so one
# engine can hold several concurrent Hydra sessions instead of closing the
# prior session on every mount. Omitting ``session`` is exact back-compat
# with the default-session behavior already exercised above.


async def _mount(engine, target, session_key=None, mounted_session_id=None, close_mock=None):
    mounted_session_id = mounted_session_id or f"session-for-{target}"

    async def fake_mount(mount_target, goal=None, credentials=None, **_kwargs):
        session = _session(mounted_session_id, target=mount_target)
        session["capabilities"] = []
        session["route_plan"] = {}
        engine.sdk.kernel.sessions[mounted_session_id] = session
        return {
            "session_id": mounted_session_id,
            "status": "mounted",
            "tools": [],
            "capabilities": [],
            "route_plan": {},
            "browser_launched": False,
            "execution_context": None,
        }

    engine.sdk.mount = fake_mount
    if close_mock is not None:
        engine.sdk.close_session = close_mock

    arguments = {"target": target}
    if session_key is not None:
        arguments["session"] = session_key
    return await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": f"mount-{session_key or 'default'}",
            "method": "tools/call",
            "params": {"name": "hydra_mount", "arguments": arguments},
        }
    )


@pytest.mark.asyncio
async def test_hydra_mount_with_explicit_session_keys_lets_two_sessions_coexist():
    engine = RealtimeMCPEngine()
    closed_session_ids = []

    async def tracking_close_session(session_id):
        closed_session_ids.append(session_id)
        return {"session_id": session_id, "status": "closed"}

    await _mount(
        engine,
        "https://a.example.com",
        session_key="a",
        mounted_session_id="session-a",
        close_mock=tracking_close_session,
    )
    await _mount(
        engine,
        "https://b.example.com",
        session_key="b",
        mounted_session_id="session-b",
        close_mock=tracking_close_session,
    )

    # Mounting "b" must not have closed "a": nothing was ever closed, and
    # both underlying Hydra sessions are still live in the kernel.
    assert closed_session_ids == []
    assert "session-a" in engine.sdk.kernel.sessions
    assert "session-b" in engine.sdk.kernel.sessions
    assert engine.session_registry == {"a": "session-a", "b": "session-b"}
    # Neither keyed mount touched the (still-unset) default session.
    assert engine.default_session_id is None


@pytest.mark.asyncio
async def test_hydra_mount_without_session_key_keeps_default_single_session_behavior():
    engine = RealtimeMCPEngine()
    closed_session_ids = []

    async def tracking_close_session(session_id):
        closed_session_ids.append(session_id)
        return {"session_id": session_id, "status": "closed"}

    await _mount(
        engine,
        "https://first.example.com",
        mounted_session_id="default-first",
        close_mock=tracking_close_session,
    )
    await _mount(
        engine,
        "https://second.example.com",
        mounted_session_id="default-second",
        close_mock=tracking_close_session,
    )

    # Back-compat: omitting "session" still closes the prior default session
    # on the next mount, exactly as before this wave.
    assert closed_session_ids == ["default-first"]
    assert engine.default_session_id == "default-second"
    assert engine.session_registry == {}


@pytest.mark.asyncio
async def test_hydra_call_tool_targets_the_session_named_by_the_session_argument():
    engine = RealtimeMCPEngine()
    calls = []

    async def fake_call_tool(session_id, tool_name, arguments):
        calls.append(session_id)
        return {"session_id": session_id, "tool_name": tool_name, "result": "ok"}

    engine.sdk.call_tool = fake_call_tool

    await _mount(engine, "https://a.example.com", session_key="a", mounted_session_id="session-a")
    await _mount(engine, "https://b.example.com", session_key="b", mounted_session_id="session-b")

    await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "hydra_call_tool",
                "arguments": {"tool_name": "extract", "session": "a"},
            },
        }
    )
    await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "hydra_call_tool",
                "arguments": {"tool_name": "extract", "session": "b"},
            },
        }
    )

    assert calls == ["session-a", "session-b"]


@pytest.mark.asyncio
async def test_hydra_call_tool_rejects_an_unknown_session_key():
    engine = RealtimeMCPEngine()

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "hydra_call_tool",
                "arguments": {"tool_name": "extract", "session": "does-not-exist"},
            },
        }
    )

    assert messages[0]["result"]["isError"] is True
    assert "Unknown session" in messages[0]["result"]["content"][0]["text"]


@pytest.mark.asyncio
async def test_hydra_inspect_session_reports_each_keyed_session_independently():
    engine = RealtimeMCPEngine()

    await _mount(engine, "https://a.example.com", session_key="a", mounted_session_id="session-a")
    await _mount(engine, "https://b.example.com", session_key="b", mounted_session_id="session-b")

    messages_a = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "hydra_inspect_session", "arguments": {"session": "a"}},
        }
    )
    messages_b = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "hydra_inspect_session", "arguments": {"session": "b"}},
        }
    )

    payload_a = json.loads(messages_a[0]["result"]["content"][0]["text"])
    payload_b = json.loads(messages_b[0]["result"]["content"][0]["text"])
    assert payload_a["session"]["session_id"] == "session-a"
    assert payload_b["session"]["session_id"] == "session-b"
