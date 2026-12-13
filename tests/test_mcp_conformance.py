"""Task 11: MCP server conformance suite.

Cross-cutting checks that every MCP capability the server already had before
Task 11 (progress, cancellation, logging, resources, prompts, protocol
negotiation) survives the bootstrap-tool/pagination/elicitation/multi-session/
http-auth additions, plus the multi-session-at-the-engine-level gap Task 11
itself introduced. All of it is real and green today, including
``test_end_to_end_mcp_handshake_covers_every_protocol_surface_and_all_bootstrap_tools``
below, which drives one full session end to end: handshake -> initialize ->
paginated tools/list -> all 4 bootstrap tools -> a paginated resources/list
page -> progress + cancellation -> serverInfo version.
"""

import asyncio
from unittest import mock

import pytest

from hydra_aci import __version__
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


@pytest.mark.asyncio
async def test_pre_existing_protocol_surfaces_are_preserved_after_bootstrap_tools():
    """Additive-only guarantee: ping, initialize, prompts, resources, and
    logging must all still work exactly as before Task 11."""
    engine = RealtimeMCPEngine()

    ping = await engine.process_request({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert ping == [{"jsonrpc": "2.0", "id": 1, "result": {}}]

    init = await engine.process_request(
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}}
    )
    capabilities = init[0]["result"]["capabilities"]
    assert capabilities["resources"]["listChanged"] is True
    assert capabilities["tools"] == {"listChanged": True}

    prompts = await engine.process_request({"jsonrpc": "2.0", "id": 3, "method": "prompts/list"})
    assert {p["name"] for p in prompts[0]["result"]["prompts"]} >= {
        "hydra_execute_web_task",
        "hydra_mount_web_session",
        "hydra_inspect_current_session",
    }

    log_set = await engine.process_request(
        {"jsonrpc": "2.0", "id": 4, "method": "logging/setLevel", "params": {"level": "debug"}}
    )
    assert log_set == [{"jsonrpc": "2.0", "id": 4, "result": {}}]
    assert engine.logging_level == "debug"


@pytest.mark.asyncio
async def test_static_tool_catalog_includes_preview_handoff_tools():
    engine = RealtimeMCPEngine()
    tools = engine.static_tools()
    # 17 original + 5 data verbs (scrape/extract/crawl/map/diff) + 7 archive
    # verbs (archive_page/pin_version/changelog/recall/compare_pages/
    # watch_pages/wayback), all added for SDK/CLI/MCP parity. Pinned
    # deliberately -- a tool appearing here unnoticed is how one route
    # silently drifts from the others.
    assert len(tools) == 29
    names = [tool["name"] for tool in tools]
    assert names[:8] == [
        "navigate",
        "hydra_execute",
        "hydra_mount",
        "hydra_probe",
        "hydra_refresh",
        "hydra_call_tool",
        "hydra_inspect_session",
        "hydra_memory",
    ]
    # PRESENCE, not position. This asserted `names[-5:]` -- a positional proxy
    # for "the preview handoff tools are in the catalog" that broke the moment
    # five data verbs were appended for SDK/CLI/MCP parity. What the test means
    # is that these tools exist; where they sit in the list is not the contract.
    assert {
        "hydra_approve",
        "hydra_run",
        "hydra_open_preview",
        "hydra_preview_status",
        "hydra_close_preview",
    } <= set(names)
    # The parity verbs must be present too, so neither set can be dropped
    # silently.
    assert {
        "hydra_scrape",
        "hydra_extract",
        "hydra_crawl",
        "hydra_map",
        "hydra_diff",
    } <= set(names)
    # ...and the archive verbs, for the same reason: an MCP client that cannot
    # reach the permanent archive has a smaller Hydra than a Python caller.
    assert {
        "hydra_archive_page",
        "hydra_pin_version",
        "hydra_changelog",
        "hydra_recall",
        "hydra_compare_pages",
        "hydra_watch_pages",
        "hydra_wayback",
    } <= set(names)


@pytest.mark.asyncio
async def test_engine_supports_multiple_concurrent_hydra_sessions():
    """Real gap 4: a single engine must be able to hold several concurrent
    Hydra sessions (keyed by an MCP-level session id) without the prior
    session being closed on every mount."""
    engine = RealtimeMCPEngine()
    engine.sdk.mount = mock.AsyncMock(
        side_effect=[
            {"session_id": "session-a", "status": "mounted"},
            {"session_id": "session-b", "status": "mounted"},
        ]
    )
    engine.sdk.close_session = mock.AsyncMock()

    await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "hydra_mount",
                "arguments": {"target": "https://a.example.com"},
                "_meta": {"mcpSessionId": "client-session-1"},
            },
        }
    )
    await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "hydra_mount",
                "arguments": {"target": "https://b.example.com"},
                "_meta": {"mcpSessionId": "client-session-2"},
            },
        }
    )

    engine.sdk.close_session.assert_not_awaited()
    assert engine.session_registry["client-session-1"] == "session-a"
    assert engine.session_registry["client-session-2"] == "session-b"


@pytest.mark.asyncio
async def test_hydra_probe_in_one_mcp_session_does_not_disturb_another():
    engine = RealtimeMCPEngine()
    engine.sdk.mount = mock.AsyncMock(return_value={"session_id": "session-a", "status": "mounted"})
    engine.sdk.probe = mock.AsyncMock(return_value={"session_id": "session-b", "status": "mounted"})
    engine.sdk.close_session = mock.AsyncMock()

    await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "hydra_mount",
                "arguments": {"target": "https://a.example.com"},
                "_meta": {"mcpSessionId": "client-session-1"},
            },
        }
    )
    await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "hydra_probe",
                "arguments": {"target": "https://b.example.com"},
                "_meta": {"mcpSessionId": "client-session-2"},
            },
        }
    )

    engine.sdk.close_session.assert_not_awaited()
    assert engine.session_registry["client-session-1"] == "session-a"
    assert engine.session_registry["client-session-2"] == "session-b"


@pytest.mark.asyncio
async def test_end_to_end_mcp_handshake_covers_every_protocol_surface_and_all_bootstrap_tools():
    """A single realistic MCP session, driven end to end through the exact
    surfaces a real client exercises: handshake -> initialize -> a paginated
    tools/list walk -> calling all 4 bootstrap tools -> a paginated
    resources/list page -> progress notifications + mid-call cancellation
    still working -> serverInfo version matching the installed package.
    """
    engine = RealtimeMCPEngine()
    engine.page_size = 3  # force multi-page walks well below the real catalog size

    # -- initialize: protocol negotiation + serverInfo version -------------
    init = await engine.process_request(
        {"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {}}
    )
    init_result = init[0]["result"]
    assert init_result["serverInfo"]["version"] == __version__
    assert init_result["capabilities"]["tools"] == {"listChanged": True}

    # -- tools/list: walk every page via nextCursor -------------------------
    tool_names: list = []
    cursor = None
    pages_seen = 0
    while True:
        params = {"cursor": cursor} if cursor else {}
        page = await engine.process_request(
            {"jsonrpc": "2.0", "id": f"tools-{pages_seen}", "method": "tools/list", "params": params}
        )
        result = page[0]["result"]
        tool_names.extend(tool["name"] for tool in result["tools"])
        pages_seen += 1
        cursor = result.get("nextCursor")
        if cursor is None:
            break
    assert pages_seen > 1, "page_size=3 must force more than one tools/list page"
    assert {
        "hydra_compile",
        "hydra_search_tools",
        "hydra_import_mcp",
        "hydra_auth_connect",
    } <= set(tool_names)

    async def _call(name, arguments, req_id):
        messages = await engine.process_request(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        return next(message["result"] for message in messages if "result" in message)

    # -- hydra_compile: discovery-only, real SDK call -----------------------
    engine.sdk.compile = mock.AsyncMock(
        return_value={"target": "https://example.com", "capabilities": []}
    )
    compile_result = await _call("hydra_compile", {"url": "https://example.com"}, "compile")
    assert compile_result["isError"] is False

    # -- hydra_search_tools: ranks the (pre-mount, static) catalog ----------
    search_result = await _call("hydra_search_tools", {"goal": "search"}, "search")
    assert search_result["isError"] is False

    # -- hydra_import_mcp: real MCPAppBridge, honest denial for an unknown app
    import_result = await _call("hydra_import_mcp", {"app": "not-configured"}, "import")
    assert import_result["isError"] is True
    assert "not-configured" in import_result["content"][0]["text"]

    # -- hydra_auth_connect: real LoginOrchestrator gate, honest precondition
    auth_result = await _call(
        "hydra_auth_connect", {"domain": "example.com", "credentials_ref": "acct"}, "auth"
    )
    assert auth_result["isError"] is True
    assert "mount" in auth_result["content"][0]["text"].lower()

    # -- resources/list: paginated too --------------------------------------
    resources_page = await engine.process_request(
        {"jsonrpc": "2.0", "id": "resources", "method": "resources/list", "params": {}}
    )
    resources_result = resources_page[0]["result"]
    assert resources_result["resources"]
    assert "nextCursor" in resources_result or len(resources_result["resources"]) <= engine.page_size

    # -- progress: a slow tool call streams notifications/progress ---------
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
        return {"content": [{"type": "text", "text": "done"}], "isError": False}

    engine.adapter.call_tool = mock.AsyncMock(side_effect=slow_call)
    stream = engine.process_request_stream(
        {
            "jsonrpc": "2.0",
            "id": "progress-request",
            "method": "tools/call",
            "params": {
                "_meta": {"progressToken": "e2e-progress"},
                "name": "slow_extract",
                "arguments": {},
            },
        }
    )
    first = await asyncio.wait_for(anext(stream), timeout=1)
    assert first["method"] == "notifications/progress"
    assert first["params"]["progressToken"] == "e2e-progress"
    release.set()
    remaining = [message async for message in stream]
    assert remaining[-1]["result"]["isError"] is False

    # -- cancellation: an in-flight call can be cancelled without a response
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_cancellable_call(_session_id, _tool_name, _arguments):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    engine.adapter.call_tool = mock.AsyncMock(side_effect=slow_cancellable_call)
    call_task = asyncio.create_task(
        engine.process_request(
            {
                "jsonrpc": "2.0",
                "id": "cancellable-request",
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
            "params": {"requestId": "cancellable-request", "reason": "e2e test"},
        }
    )
    assert cancel_messages == []
    assert await asyncio.wait_for(call_task, timeout=1) == []
    assert cancelled.is_set()
