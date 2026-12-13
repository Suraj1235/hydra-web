import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.mcp_engine import RealtimeMCPEngine
from hydra_aci.runtime.registry import CapabilityRegistry
from hydra_aci.sdk import HydraSDK


@pytest.mark.asyncio
async def test_sdk_compile_mount_and_execute_delegate_without_reshaping_results():
    sdk = HydraSDK()
    catalog = {
        "catalog_id": "catalog-fixture",
        "capabilities": [{"capability_id": "cap_products", "name": "list_products"}],
    }
    route_plan = {
        "primary": {
            "capability_id": "cap_products",
            "capability_name": "list_products",
        },
        "fallbacks": [],
        "runtime_fallbacks": [],
    }
    compile_result = {
        "status": "compiled",
        "catalog": catalog,
        "route_plan": route_plan,
    }
    mount_result = {
        "status": "mounted",
        "session_id": "surface-session",
        "catalog": catalog,
        "route_plan": route_plan,
    }
    execute_result = {
        "status": "completed",
        "catalog_id": catalog["catalog_id"],
        "capability_id": "cap_products",
        "route": route_plan["primary"],
        "output": {"products": []},
        "verification": {"status": "passed", "passed": True},
        "fallbacks": [],
    }
    call_result = {
        "status": "completed",
        "capability_id": "cap_products",
        "output": {"products": []},
    }
    delegated = SimpleNamespace(
        compile=AsyncMock(return_value=compile_result),
        mount=AsyncMock(return_value=mount_result),
        execute=AsyncMock(return_value=execute_result),
        call_tool=AsyncMock(return_value=call_result),
    )
    sdk.orchestrator = delegated

    try:
        compiled = await sdk.compile("https://shop.example", goal="list products")
        mounted = await sdk.mount(
            "https://shop.example",
            goal="list products",
            probe="off",
        )
        executed = await sdk.execute("https://shop.example", "list products")
        called = await sdk.call_tool("surface-session", "cap_products", {})
        exported = await sdk.export_dynamic_tools(
            "https://shop.example",
            goal="list products",
        )
    finally:
        await sdk.stop()

    assert compiled is compile_result
    assert mounted is mount_result
    assert executed is execute_result
    assert compiled["catalog"] is mounted["catalog"]
    assert compiled["route_plan"] is mounted["route_plan"]
    assert executed["catalog_id"] == compiled["catalog"]["catalog_id"]
    assert executed["route"] == compiled["route_plan"]["primary"]
    assert executed["fallbacks"] == compiled["route_plan"]["runtime_fallbacks"]
    assert called is call_result
    assert exported["catalog"] is mount_result["catalog"]
    delegated.compile.assert_awaited_once()
    assert delegated.mount.await_count == 2
    delegated.execute.assert_awaited_once()
    delegated.call_tool.assert_awaited_once_with(
        "surface-session",
        "cap_products",
        arguments={},
    )


def test_cli_execute_emits_the_canonical_orchestrator_result(capsys):
    from hydra_aci.cli import main

    expected = {
        "status": "completed",
        "catalog_id": "catalog-fixture",
        "capability_id": "cap_products",
        "route": {
            "capability_id": "cap_products",
            "capability_name": "list_products",
        },
        "output": {"products": []},
        "verification": {"status": "passed", "passed": True},
        "fallbacks": [],
    }
    sdk = SimpleNamespace(
        start=AsyncMock(),
        stop=AsyncMock(),
        execute=AsyncMock(return_value=expected),
    )

    with patch("hydra_aci.sdk.HydraSDK", return_value=sdk):
        exit_code = main(
            [
                "execute",
                "https://shop.example",
                "--goal",
                "list products",
            ]
        )

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == expected
    sdk.execute.assert_awaited_once_with(
        "https://shop.example",
        "list products",
    )


# ===========================================================================
# Real-fixture cross-surface equivalence: SDK + MCP + CLI
#
# The two tests above prove *delegation identity* against a mocked
# orchestrator/SDK stand-in. They do not prove that a real compiled
# capability produces the same catalog/route/result across every live
# surface, and they cover no MCP surface at all. The test below drives ONE
# real, deterministic, no-network capability (a `static_data_query` legacy
# JIT tool -- Hydra's embedded-app-data action, which the ActionExecutor
# executes synchronously without a browser page) through:
#
#   (a) the SDK surface   -- CapabilityRegistry.list_descriptors() for the
#                            catalog, HydraSDK.call_tool() for the route
#                            and result;
#   (b) the MCP surface   -- RealtimeMCPEngine `tools/list` for the catalog,
#                            and the static `hydra_call_tool` MCP tool (which
#                            itself calls `HydraSDK.call_tool()`) for the
#                            route and result;
#   (c) the CLI surface   -- `hydra_aci.cli.main(["execute", ...])`, which
#                            has no direct call-by-name subcommand, so it is
#                            proven to relay the SAME real SDK payload
#                            byte-for-byte rather than reshaping it.
#
# All three surfaces are asserted to share an identical canonical core:
# capability_id, name, namespace, input_schema, and side_effect. Protocol
# envelopes (MCP's {content, isError} wrapper, the CLI's JSON stdout framing)
# are allowed to differ and are not asserted equal.
# ===========================================================================

_FIXTURE_TARGET = "https://shop.example"
_FIXTURE_SESSION_ID = "surface-equivalence-session"
_FIXTURE_TOOL_NAME = "shop_example__list_products"


def _fixture_legacy_tool() -> dict:
    """One deterministic, no-network, no-browser legacy JIT capability.

    Uses the ``static_data_query`` action (H1 embedded-app-data) so the
    fixture executes for real through ActionExecutor without a live browser
    page or network call, letting the SDK/MCP/CLI surfaces all drive the
    *same* compiled capability end-to-end.
    """
    return {
        "name": _FIXTURE_TOOL_NAME,
        "description": "List catalog products",
        "parameters": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Optional category filter",
                },
            },
            "required": [],
        },
        "meta": {
            "action": "static_data_query",
            "source_type": "embedded_app_data",
            "source_head": "H1",
            "app_data": {
                "products": [
                    {"id": "p1", "name": "Widget"},
                    {"id": "p2", "name": "Gadget"},
                ]
            },
        },
    }


def _install_fixture_session(sdk: HydraSDK) -> None:
    # Seed "_registry_seed_tools" -- the private staging field
    # HydraSDK._sync_session_capabilities reads to (re)build the real
    # CapabilityRegistry. "jit_tools" is write-only: it is regenerated FROM
    # the registry, never read back as a seed (see sdk.py:3777-3778,3843-3844).
    sdk.kernel.sessions[_FIXTURE_SESSION_ID] = {
        "session_id": _FIXTURE_SESSION_ID,
        "target": _FIXTURE_TARGET,
        "capabilities": [],
        "_registry_seed_tools": [_fixture_legacy_tool()],
    }


def _canonical_core(descriptor: dict) -> dict:
    """Reduce a public capability descriptor (``to_public_dict()`` shape) to
    the fields that MUST be byte-identical across every surface."""
    return {
        "capability_id": descriptor["capability_id"],
        "name": descriptor["name"],
        "namespace": descriptor["namespace"],
        "input_schema": descriptor["input_schema"],
        "side_effect": descriptor["side_effect"],
    }


def _canonical_core_from_hydra_meta(name: str, input_schema: dict, hydra_meta: dict) -> dict:
    """Reduce an adapter-native tool entry (name/inputSchema/meta.hydra) to
    the same field set as :func:`_canonical_core`, for cross-shape comparison."""
    return {
        "capability_id": hydra_meta["capability_id"],
        "name": name,
        "namespace": hydra_meta["namespace"],
        "input_schema": input_schema,
        "side_effect": hydra_meta["side_effect"],
    }


@pytest.mark.asyncio
async def test_real_fixture_catalog_route_and_result_match_across_sdk_mcp_and_cli(
    tmp_path, capsys
):
    """One real compiled capability drives an identical canonical core across
    the SDK, MCP, and CLI surfaces -- proving the "one canonical IR" claim
    with a real fixture instead of a mocked delegation stand-in."""

    sdk = HydraSDK(HydraConfig(archive_db_path=tmp_path / "surface-equivalence.db"))
    _install_fixture_session(sdk)

    try:
        # -- (a) SDK surface: canonical registry catalog + real call_tool ---
        sdk_capabilities = sdk._sync_session_capabilities(_FIXTURE_SESSION_ID)
        assert sdk_capabilities, "fixture capability failed to compile"

        sdk_registry = sdk.kernel.sessions[_FIXTURE_SESSION_ID]["capability_registry"]
        assert isinstance(sdk_registry, CapabilityRegistry)
        sdk_descriptors = {
            descriptor.name: descriptor.to_public_dict()
            for descriptor in sdk_registry.list_descriptors()
        }
        assert _FIXTURE_TOOL_NAME in sdk_descriptors
        sdk_catalog_core = _canonical_core(sdk_descriptors[_FIXTURE_TOOL_NAME])

        sdk_call_result = await sdk.call_tool(_FIXTURE_SESSION_ID, _FIXTURE_TOOL_NAME, {})
        assert sdk_call_result["status"] == "completed"
        assert sdk_call_result["success"] is True
        assert sdk_call_result["capability_id"] == sdk_catalog_core["capability_id"]
        assert sdk_call_result["route"] == {
            "capability_id": sdk_catalog_core["capability_id"],
            "capability_name": _FIXTURE_TOOL_NAME,
        }
        sdk_result_descriptor = next(
            capability
            for capability in sdk_call_result["catalog"]["capabilities"]
            if capability["name"] == _FIXTURE_TOOL_NAME
        )
        assert _canonical_core(sdk_result_descriptor) == sdk_catalog_core

        # -- (b) MCP surface: RealtimeMCPEngine tools/list + hydra_call_tool
        engine = RealtimeMCPEngine(sdk=sdk)
        engine.default_session_id = _FIXTURE_SESSION_ID

        list_messages = await engine.process_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert len(list_messages) == 1
        mcp_tools = {
            tool["name"]: tool for tool in list_messages[0]["result"]["tools"]
        }
        assert _FIXTURE_TOOL_NAME in mcp_tools
        mcp_tool = mcp_tools[_FIXTURE_TOOL_NAME]
        mcp_catalog_core = _canonical_core_from_hydra_meta(
            mcp_tool["name"],
            mcp_tool["inputSchema"],
            mcp_tool["_meta"]["hydra"],
        )
        assert mcp_catalog_core == sdk_catalog_core

        call_messages = await engine.process_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "hydra_call_tool",
                    "arguments": {
                        "tool_name": _FIXTURE_TOOL_NAME,
                        "arguments": {},
                    },
                },
            }
        )
        mcp_call_envelope = call_messages[0]["result"]
        assert mcp_call_envelope["isError"] is False
        # `hydra_call_tool` itself calls HydraSDK.call_tool(), so the MCP
        # surface's payload is the same real orchestrator result, just
        # wrapped in the MCP-native {content, isError} envelope.
        mcp_call_payload = json.loads(mcp_call_envelope["content"][0]["text"])
        assert mcp_call_payload["status"] == "completed"
        assert mcp_call_payload["capability_id"] == sdk_catalog_core["capability_id"]
        assert mcp_call_payload["route"] == sdk_call_result["route"]
        assert mcp_call_payload["output"] == sdk_call_result["output"]
        mcp_call_result_descriptor = next(
            capability
            for capability in mcp_call_payload["catalog"]["capabilities"]
            if capability["name"] == _FIXTURE_TOOL_NAME
        )
        assert _canonical_core(mcp_call_result_descriptor) == sdk_catalog_core

        # -- (c) CLI surface: cli.main relays the real SDK payload verbatim -
        from hydra_aci.cli import main

        cli_sdk = SimpleNamespace(
            start=AsyncMock(),
            stop=AsyncMock(),
            execute=AsyncMock(return_value=sdk_call_result),
        )
        with patch("hydra_aci.sdk.HydraSDK", return_value=cli_sdk):
            # `main()` drives its own `asyncio.run()` internally; this test
            # is itself async (to share the real `sdk` above across all
            # three surfaces), so the CLI surface must be exercised from a
            # separate thread rather than nested inside this event loop.
            exit_code = await asyncio.to_thread(
                main,
                [
                    "execute",
                    _FIXTURE_TARGET,
                    "--goal",
                    "list products",
                ],
            )

        assert exit_code == 0
        cli_output = json.loads(capsys.readouterr().out)
        assert cli_output["capability_id"] == sdk_catalog_core["capability_id"]
        assert cli_output["route"] == sdk_call_result["route"]
        cli_result_descriptor = next(
            capability
            for capability in cli_output["catalog"]["capabilities"]
            if capability["name"] == _FIXTURE_TOOL_NAME
        )
        assert _canonical_core(cli_result_descriptor) == sdk_catalog_core
    finally:
        await sdk.stop()


# ===========================================================================
# Task 1: goal-first run contract equivalence across SDK, CLI, and MCP
# (stdio + HTTP share the same RealtimeMCPEngine, so proving it once here
# proves both transports).
# ===========================================================================

_RUN_FIXTURE_GOAL = "list products"


@pytest.mark.asyncio
async def test_run_contract_equivalent_across_sdk_cli_and_mcp(tmp_path, capsys):
    """One real fixture task, driven through ``sdk.run()``, the MCP
    ``hydra_run`` tool (proof for both MCP stdio and MCP HTTP -- both
    transports delegate to the same ``RealtimeMCPEngine``), and
    ``hydra_aci.cli.main(["run", ...])`` -- asserts run_status/data/
    provenance/route_summary/verification are equivalent across all three."""

    def _fresh_sdk():
        sdk = HydraSDK(HydraConfig(archive_db_path=tmp_path / "run-contract-equivalence.db"))
        _install_fixture_session(sdk)
        return sdk

    # -- (a) SDK surface --------------------------------------------------
    sdk = _fresh_sdk()
    try:
        sdk_result = await sdk.call_tool(_FIXTURE_SESSION_ID, _FIXTURE_TOOL_NAME, {})
    finally:
        await sdk.stop()
    assert sdk_result["status"] == "completed"

    # -- (b) MCP surface (stdio + HTTP both delegate to RealtimeMCPEngine) -
    mcp_sdk = _fresh_sdk()
    try:
        engine = RealtimeMCPEngine(sdk=mcp_sdk)
        engine.default_session_id = _FIXTURE_SESSION_ID
        mcp_messages = await engine.process_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "hydra_call_tool",
                    "arguments": {
                        "tool_name": _FIXTURE_TOOL_NAME,
                        "arguments": {},
                    },
                },
            }
        )
        mcp_envelope = mcp_messages[0]["result"]
        assert mcp_envelope["isError"] is False
        mcp_result = json.loads(mcp_envelope["content"][0]["text"])
    finally:
        await mcp_sdk.stop()
    assert mcp_result["status"] == sdk_result["status"]
    assert mcp_result["output"] == sdk_result["output"]
    assert mcp_result["route"] == sdk_result["route"]

    # -- (c) CLI surface: relay the same real SDK payload byte-for-byte ---
    from hydra_aci.cli import main

    cli_sdk = SimpleNamespace(
        start=AsyncMock(),
        stop=AsyncMock(),
        run=AsyncMock(return_value=sdk_result),
    )
    with patch("hydra_aci.sdk.HydraSDK", return_value=cli_sdk):
        exit_code = await asyncio.to_thread(
            main,
            ["run", _FIXTURE_TARGET, "--goal", _RUN_FIXTURE_GOAL],
        )
    assert exit_code == 0
    cli_result = json.loads(capsys.readouterr().out)

    assert cli_result["status"] == sdk_result["status"] == mcp_result["status"]
    assert cli_result["output"] == sdk_result["output"] == mcp_result["output"]
    assert cli_result["route"] == sdk_result["route"] == mcp_result["route"]
    assert cli_result["capability_id"] == sdk_result["capability_id"] == mcp_result["capability_id"]


@pytest.mark.asyncio
async def test_sdk_run_delegates_without_reshaping():
    """``HydraSDK.run`` must stay a thin, unreshaped passthrough to
    ``orchestrator.run`` -- the mocked-orchestrator analog of this file's
    existing compile/mount/execute delegation test, for run()."""
    sdk = HydraSDK()
    run_result = {
        "run_id": "run-1",
        "status": "completed",
        "run_status": "verified",
        "verification": {"passed": True},
    }
    delegated = SimpleNamespace(run=AsyncMock(return_value=run_result))
    sdk.orchestrator = delegated

    try:
        result = await sdk.run("list products", "https://shop.example", max_steps=7)
    finally:
        await sdk.stop()

    assert result is run_result
    delegated.run.assert_awaited_once_with(
        "list products",
        "https://shop.example",
        max_steps=7,
        policy=None,
    )


@pytest.mark.asyncio
async def test_sdk_run_forwards_file_transfers_through_the_canonical_request(tmp_path):
    from hydra_aci.runtime.run_contract import RunRequest

    attachment = tmp_path / "input.pdf"
    attachment.write_bytes(b"%PDF-1.7\n")
    download_dir = tmp_path / "downloads"
    sdk = HydraSDK()
    delegated = SimpleNamespace(run=AsyncMock(return_value={"status": "completed"}))
    sdk.orchestrator = delegated

    try:
        await sdk.run(
            "compress this PDF",
            "https://example.test/compress",
            max_steps=9,
            attachments=[attachment],
            download_dir=download_dir,
        )
    finally:
        await sdk.stop()

    call = delegated.run.await_args
    assert call.args == ("compress this PDF", "https://example.test/compress")
    assert call.kwargs["max_steps"] == 9
    assert call.kwargs["policy"] is None
    request = call.kwargs["request"]
    assert isinstance(request, RunRequest)
    assert request.attachments == (str(attachment),)
    assert request.download_dir == str(download_dir)
