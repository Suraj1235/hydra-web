"""Task 10 Wave 3: pool lifecycle wiring + goal-lazy upstream tool attach.

Three properties this wave adds proof for:

1. Repeated ``MCPAppBridge.call_tool``/``compile_available_capabilities_report``
   calls against the same trusted app reuse ONE pooled subprocess -- the
   pool integrated into the bridge in Task 10 Wave 2 is actually exercised
   end-to-end through a real (fixture) subprocess, not just the fake-spawner
   unit tests in ``tests/test_mcp_pool.py``.
2. ``HydraSDK.stop()`` closes every pooled upstream connection the bridge
   opened -- no subprocess is left running after a session/SDK shuts down.
3. ``HydraSDK._attach_mcp_app_capabilities`` attaches every compiled upstream
   capability when no goal is supplied (the original eager behavior, kept as
   the default) but filters down to goal-relevant capabilities when a goal
   is supplied, without ever stranding a session with zero capabilities when
   the goal matches nothing.
"""

from __future__ import annotations

import sys
import textwrap

import pytest

from hydra_aci.mcp_app_bridge import MCPAppBridge, MCPAppSpec, MCPImportReport
from hydra_aci.sdk import HydraSDK, _filter_mcp_capabilities_by_goal
from hydra_aci.trust import MCPTrustStore


def _write_counting_fake_server(tmp_path, *, launches_log):
    """A stdio fake MCP server that logs every process start.

    Distinct from the fixture server in ``tests/test_mcp_app_bridge.py`` in
    that it appends one line to ``launches_log`` on every launch, so tests
    can assert the pool spawned exactly one process across many logical
    calls instead of one process per call.
    """

    server = tmp_path / "counting_fake_mcp_server.py"
    server.write_text(
        textwrap.dedent(
            f"""
            import json
            import sys
            from pathlib import Path

            Path({str(launches_log)!r}).open("a", encoding="utf-8").write("launched\\n")

            for line in sys.stdin:
                request = json.loads(line)
                method = request.get("method")
                req_id = request.get("id")
                if method == "initialize":
                    result = {{
                        "protocolVersion": "2025-11-25",
                        "capabilities": {{"tools": {{}}}},
                        "serverInfo": {{"name": "counting-fake", "version": "1.0.0"}},
                    }}
                elif method == "tools/list":
                    result = {{
                        "tools": [
                            {{
                                "name": "ping",
                                "description": "ping the fixture server",
                                "inputSchema": {{"type": "object", "properties": {{}}}},
                            }}
                        ]
                    }}
                elif method == "tools/call":
                    result = {{
                        "content": [{{"type": "text", "text": "pong"}}],
                        "isError": False,
                    }}
                else:
                    result = {{}}
                print(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": result}}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    return server


@pytest.mark.asyncio
async def test_bridge_reuses_one_pooled_process_across_many_calls(tmp_path):
    launches_log = tmp_path / "launches.log"
    server = _write_counting_fake_server(tmp_path, launches_log=launches_log)

    bridge = MCPAppBridge(
        specs=[MCPAppSpec(name="counter", command=sys.executable, args=[str(server)])],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )
    bridge.approve_app("counter", reason="pool lifecycle fixture")

    try:
        # One compile pass (a list_tools) plus several call_tool invocations
        # -- under the old process-per-call bridge each of these spawned its
        # own subprocess; pooled, they all share one.
        capabilities = await bridge.compile_available_capabilities()
        tool_name = next(
            cap["tool_name"] for cap in capabilities if cap["tool_name"] == "counter__ping"
        )
        for _ in range(4):
            result = await bridge.call_tool(tool_name, {})
            assert result["isError"] is False

        assert launches_log.read_text(encoding="utf-8").count("launched") == 1
        assert len(bridge._pool) == 1
    finally:
        await bridge.aclose()


@pytest.mark.asyncio
async def test_sdk_stop_closes_pooled_mcp_connections(tmp_path):
    launches_log = tmp_path / "launches.log"
    server = _write_counting_fake_server(tmp_path, launches_log=launches_log)

    sdk = HydraSDK()
    sdk.mcp_app_bridge = MCPAppBridge(
        specs=[MCPAppSpec(name="counter", command=sys.executable, args=[str(server)])],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )
    sdk.mcp_app_bridge.approve_app("counter", reason="sdk stop fixture")

    capabilities = await sdk.mcp_app_bridge.compile_available_capabilities()
    tool_name = next(
        cap["tool_name"] for cap in capabilities if cap["tool_name"] == "counter__ping"
    )
    await sdk.mcp_app_bridge.call_tool(tool_name, {})

    pool = sdk.mcp_app_bridge._pool
    assert len(pool) == 1
    connection = next(iter(pool._connections.values()))
    assert await connection.is_healthy() is True

    await sdk.stop()

    assert len(pool) == 0
    assert await connection.is_healthy() is False
    # The underlying subprocess is actually gone, not just marked closed.
    assert connection.transport._proc is None


# ── Goal-lazy attach ─────────────────────────────────────────────────────────


class _FakeMultiAppBridge:
    """A bridge double exposing only the surface ``_attach_mcp_app_capabilities`` uses."""

    def __init__(self, capabilities):
        self.specs = {"weather": object(), "github": object()}
        self._capabilities = capabilities

    async def compile_available_capabilities_report(self):
        return MCPImportReport(capabilities=list(self._capabilities), failures=[])


def _capability(*, app, tool, description):
    return {
        "id": f"cap:{app}:{tool}",
        "name": f"{app}__{tool}",
        "tool_name": f"{app}__{tool}",
        "namespace": f"mcp_app.{app}",
        "description": description,
    }


def _sample_capabilities():
    return [
        _capability(app="weather", tool="forecast", description="Get the weather forecast for a city"),
        _capability(app="github", tool="create_issue", description="Create a GitHub issue in a repository"),
    ]


@pytest.mark.asyncio
async def test_attach_mcp_app_capabilities_is_eager_without_a_goal():
    sdk = HydraSDK()
    sdk.mcp_app_bridge = _FakeMultiAppBridge(_sample_capabilities())
    sdk.kernel.sessions["s1"] = {"head_capabilities": [], "events": []}

    attached = await sdk._attach_mcp_app_capabilities("s1")

    session = sdk.kernel.sessions["s1"]
    names = {cap["tool_name"] for cap in session["head_capabilities"]}
    assert attached is True
    assert names == {"weather__forecast", "github__create_issue"}
    assert session["mcp_app_summary"]["imported_capabilities"] == 2
    assert session["mcp_app_summary"]["attached_capabilities"] == 2


@pytest.mark.asyncio
async def test_attach_mcp_app_capabilities_filters_by_goal_when_provided():
    sdk = HydraSDK()
    sdk.mcp_app_bridge = _FakeMultiAppBridge(_sample_capabilities())
    sdk.kernel.sessions["s2"] = {"head_capabilities": [], "events": []}

    attached = await sdk._attach_mcp_app_capabilities(
        "s2", goal="check the weather forecast before I travel"
    )

    session = sdk.kernel.sessions["s2"]
    names = {cap["tool_name"] for cap in session["head_capabilities"]}
    assert attached is True
    assert names == {"weather__forecast"}
    assert session["mcp_app_summary"]["imported_capabilities"] == 2
    assert session["mcp_app_summary"]["attached_capabilities"] == 1


@pytest.mark.asyncio
async def test_attach_mcp_app_capabilities_falls_back_to_all_when_goal_matches_nothing():
    sdk = HydraSDK()
    sdk.mcp_app_bridge = _FakeMultiAppBridge(_sample_capabilities())
    sdk.kernel.sessions["s3"] = {"head_capabilities": [], "events": []}

    attached = await sdk._attach_mcp_app_capabilities(
        "s3", goal="book a dentist appointment for tuesday"
    )

    session = sdk.kernel.sessions["s3"]
    names = {cap["tool_name"] for cap in session["head_capabilities"]}
    assert attached is True
    assert names == {"weather__forecast", "github__create_issue"}
    assert session["mcp_app_summary"]["attached_capabilities"] == 2


def test_filter_mcp_capabilities_by_goal_unit():
    capabilities = _sample_capabilities()

    assert _filter_mcp_capabilities_by_goal(capabilities, None) == capabilities
    assert _filter_mcp_capabilities_by_goal(capabilities, "") == capabilities
    assert _filter_mcp_capabilities_by_goal([], "weather") == []

    filtered = _filter_mcp_capabilities_by_goal(capabilities, "open a github issue please")
    assert [cap["tool_name"] for cap in filtered] == ["github__create_issue"]
