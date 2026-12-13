"""MCP tool metadata and result-shape contracts shared by real hosts."""

from __future__ import annotations

from unittest import mock

import pytest

from hydra_aci.mcp_engine import RealtimeMCPEngine


def test_every_static_tool_has_typed_metadata_and_safety_annotations() -> None:
    tools = RealtimeMCPEngine().static_tools()

    assert tools
    for tool in tools:
        assert isinstance(tool.get("title"), str) and tool["title"].strip(), tool["name"]
        assert tool["inputSchema"]["type"] == "object", tool["name"]
        assert tool["outputSchema"]["type"] == "object", tool["name"]
        assert set(tool["annotations"]) == {
            "readOnlyHint",
            "destructiveHint",
            "idempotentHint",
            "openWorldHint",
        }, tool["name"]
        assert all(isinstance(value, bool) for value in tool["annotations"].values())

    by_name = {tool["name"]: tool for tool in tools}
    assert by_name["hydra_inspect_session"]["annotations"]["readOnlyHint"] is True
    assert by_name["hydra_compile"]["annotations"]["readOnlyHint"] is True
    assert by_name["hydra_run"]["annotations"]["destructiveHint"] is True
    assert by_name["hydra_call_tool"]["annotations"]["destructiveHint"] is True
    assert "Task 2" not in by_name["hydra_run"]["inputSchema"]["properties"]["target"][
        "description"
    ]


def test_dynamic_capability_annotations_come_from_canonical_side_effect() -> None:
    engine = RealtimeMCPEngine()
    capabilities = [
        {
            "id": "read-cap",
            "name": "read_catalog",
            "namespace": "shop",
            "description": "Read the current catalog",
            "input_schema": {"type": "object", "properties": {}},
            "output_schema": {
                "type": "object",
                "properties": {"items": {"type": "array"}},
            },
            "side_effect": "read_only",
            "source_type": "api",
        },
        {
            "id": "delete-cap",
            "name": "delete_account",
            "namespace": "shop",
            "description": "Delete an account",
            "input_schema": {"type": "object", "properties": {}},
            "side_effect": "destructive",
            "source_type": "browser_action",
        },
    ]

    read_tool, delete_tool = engine.adapter.from_capabilities(capabilities)

    assert read_tool["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    assert read_tool["outputSchema"]["properties"]["items"]["type"] == "array"
    assert delete_tool["annotations"]["readOnlyHint"] is False
    assert delete_tool["annotations"]["destructiveHint"] is True
    assert delete_tool["annotations"]["idempotentHint"] is False


@pytest.mark.asyncio
async def test_tool_call_returns_structured_content_and_legacy_text() -> None:
    engine = RealtimeMCPEngine()
    engine.sdk.compile = mock.AsyncMock(
        return_value={
            "target": "https://example.com",
            "capabilities": [{"name": "search"}],
        }
    )

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "hydra_compile",
                "arguments": {"url": "https://example.com"},
            },
        }
    )
    result = next(message["result"] for message in messages if "result" in message)

    assert result["isError"] is False
    assert result["structuredContent"]["target"] == "https://example.com"
    assert result["structuredContent"]["capabilities"][0]["name"] == "search"
    assert result["content"][0]["type"] == "text"


@pytest.mark.asyncio
async def test_tool_error_has_redacted_structured_error() -> None:
    engine = RealtimeMCPEngine()
    engine.sdk.compile = mock.AsyncMock(
        side_effect=RuntimeError("token=must-not-escape failed")
    )

    messages = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "hydra_compile",
                "arguments": {"url": "https://example.com"},
            },
        }
    )
    result = next(message["result"] for message in messages if "result" in message)

    assert result["isError"] is True
    assert result["structuredContent"]["ok"] is False
    assert "must-not-escape" not in str(result)
