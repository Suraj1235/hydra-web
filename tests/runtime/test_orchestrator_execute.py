import importlib
from unittest.mock import AsyncMock

import pytest

from hydra_aci.runtime.route import ExecutionPlan, FallbackReason, PlanBudget, RouteRef
from hydra_aci.runtime.run_contract import RunStatus
from hydra_aci.sdk import HydraSDK


CAPABILITY_ID = "cap_products"
MOUNTED = {
    "session_id": "execute-session",
    "status": "mounted",
    "capabilities": [
        {
            "capability_id": CAPABILITY_ID,
            "name": "list_products",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        }
    ],
    "route_plan": {
        "primary": {
            "capability_id": CAPABILITY_ID,
            "capability_name": "list_products",
        },
        "fallbacks": [],
        "runtime_fallbacks": [],
    },
}


@pytest.mark.asyncio
async def test_execute_returns_verified_call_result_and_always_closes_workspace():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    expected = {
        "status": "completed",
        "output": {"products": ["Hydra Stand"]},
        "capability_id": CAPABILITY_ID,
        "route": MOUNTED["route_plan"]["primary"],
        "verification": {"status": "passed", "passed": True},
        "fallbacks": [],
    }
    orchestrator.mount = AsyncMock(return_value=MOUNTED)
    orchestrator.call_tool = AsyncMock(return_value=expected)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})

    try:
        result = await orchestrator.execute(
            "https://shop.example",
            "list products",
        )
    finally:
        await sdk.stop()

    assert result is expected
    orchestrator.close.assert_awaited_once_with("execute-session")


@pytest.mark.asyncio
async def test_execute_drives_llm_agent_loop_when_key_present(monkeypatch):
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.mount = AsyncMock(return_value=MOUNTED)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    loop_result = {"status": "completed", "results": [{"ok": True}], "steps": 1}
    orchestrator._agent_loop = AsyncMock(return_value=loop_result)
    orchestrator.call_tool = AsyncMock()  # the static walk must NOT run on the LLM path
    # Force the autonomous path (a resolved LLM policy) without needing a real key.
    monkeypatch.setattr(
        orchestrator, "_resolve_policy", lambda policy: policy or "llm-policy"
    )

    try:
        result = await orchestrator.execute("https://shop.example", "list products")
    finally:
        await sdk.stop()

    assert result is loop_result
    orchestrator._agent_loop.assert_awaited_once()
    orchestrator.call_tool.assert_not_awaited()
    # max_steps is sourced from config.autonomous_max_steps.
    assert orchestrator._agent_loop.await_args.args[3] == sdk.config.autonomous_max_steps


@pytest.mark.asyncio
async def test_execute_uses_static_walk_when_no_llm_key(monkeypatch):
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.mount = AsyncMock(return_value=MOUNTED)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    expected = {
        "status": "completed",
        "verification": {"status": "passed", "passed": True},
    }
    orchestrator.call_tool = AsyncMock(return_value=expected)
    monkeypatch.setattr(orchestrator, "_resolve_policy", lambda policy: None)

    try:
        result = await orchestrator.execute("https://shop.example", "list products")
    finally:
        await sdk.stop()

    assert result["status"] == "completed"
    orchestrator.call_tool.assert_awaited()


@pytest.mark.asyncio
async def test_execute_closes_workspace_when_capability_call_fails():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.mount = AsyncMock(return_value=MOUNTED)
    orchestrator.call_tool = AsyncMock(side_effect=RuntimeError("structured call failed"))
    orchestrator.close = AsyncMock(return_value={"status": "closed"})

    try:
        with pytest.raises(RuntimeError, match="structured call failed"):
            await orchestrator.execute(
                "https://shop.example",
                "list products",
            )
    finally:
        await sdk.stop()

    orchestrator.close.assert_awaited_once_with("execute-session")


@pytest.mark.asyncio
async def test_execute_uses_read_only_fallback_and_records_typed_reason():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    mounted = {
        **MOUNTED,
        "capabilities": [
            {**MOUNTED["capabilities"][0], "side_effect": "read_only"},
            {
                "capability_id": "cap_products_fallback",
                "name": "list_products_fallback",
                "side_effect": "read_only",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            },
        ],
        "route_plan": {
            **MOUNTED["route_plan"],
            "fallbacks": [
                {
                    "capability_id": "cap_products_fallback",
                    "capability_name": "list_products_fallback",
                }
            ],
        },
    }
    failed = {
        "status": "failed",
        "verification": {"status": "failed", "passed": False},
        "fallbacks": [],
    }
    succeeded = {
        "status": "completed",
        "verification": {"status": "passed", "passed": True},
        "output": {"products": []},
        "fallbacks": [],
    }
    orchestrator.mount = AsyncMock(return_value=mounted)
    orchestrator.call_tool = AsyncMock(side_effect=[failed, succeeded])
    orchestrator.close = AsyncMock(return_value={"status": "closed"})

    try:
        result = await orchestrator.execute("https://shop.example", "list products")
    finally:
        await sdk.stop()

    assert result is succeeded
    assert result["fallbacks"] == [
        {
            "route": mounted["route_plan"]["primary"],
            "reason": "output_invalid",
        }
    ]
    assert orchestrator.call_tool.await_count == 2


@pytest.mark.asyncio
async def test_execute_does_not_fallback_after_consequential_route_failure():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    mounted = {
        **MOUNTED,
        "capabilities": [
            {**MOUNTED["capabilities"][0], "side_effect": "mutating"},
            {
                "capability_id": "cap_products_fallback",
                "name": "list_products_fallback",
                "side_effect": "read_only",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            },
        ],
        "route_plan": {
            **MOUNTED["route_plan"],
            "fallbacks": [
                {
                    "capability_id": "cap_products_fallback",
                    "capability_name": "list_products_fallback",
                }
            ],
        },
    }
    failed = {
        "status": "failed",
        "verification": {"status": "failed", "passed": False},
        "fallbacks": [],
    }
    orchestrator.mount = AsyncMock(return_value=mounted)
    orchestrator.call_tool = AsyncMock(return_value=failed)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})

    try:
        result = await orchestrator.execute("https://shop.example", "list products")
    finally:
        await sdk.stop()

    assert result is failed
    orchestrator.call_tool.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_consumes_the_mounted_plan_without_forcing_a_browser():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    called = {
        "status": "completed",
        "verification": {"status": "passed", "passed": True},
        "trace": [{"tool": "list_products", "status": "success"}],
        "browser_launched": False,
        "fallbacks": [],
    }
    orchestrator.mount = AsyncMock(return_value={**MOUNTED, "browser_launched": False})
    orchestrator.call_tool = AsyncMock(return_value=called)
    orchestrator.close = AsyncMock(
        return_value={"status": "closed", "execution_context": {"terminal": True}}
    )

    try:
        result = await orchestrator.run(
            "list products",
            "https://shop.example",
            max_steps=3,
        )
    finally:
        await sdk.stop()

    assert result["status"] == "completed"
    assert result["steps"] == 1
    assert result["browser_launched"] is False
    assert result["execution_context"] == {"terminal": True}
    orchestrator.call_tool.assert_awaited_once()
    orchestrator.close.assert_awaited_once_with("execute-session")


def _structured_tool():
    return {
        "name": "list_products",
        "description": "List products",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://shop.example/api/products",
            "source_type": "openapi",
        },
    }


@pytest.mark.asyncio
async def test_call_tool_restores_ready_state_after_dispatch_exception():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    tool = _structured_tool()
    sdk._scout = AsyncMock(
        return_value=({"api_found": True, "fallback_tools": [tool]}, None)
    )
    sdk.executor.execute = AsyncMock(side_effect=RuntimeError("upstream failed"))

    mounted = await orchestrator.mount(
        "https://shop.example",
        goal="list products",
        probe="off",
    )
    try:
        with pytest.raises(RuntimeError, match="upstream failed"):
            await orchestrator.call_tool(
                mounted["session_id"],
                mounted["route_plan"]["primary"]["capability_id"],
                {},
            )
        runtime = sdk.kernel.sessions[mounted["session_id"]]["runtime"]
        assert runtime.snapshot().state.value == "ready"
    finally:
        await orchestrator.close(mounted["session_id"])
        await sdk.stop()


@pytest.mark.asyncio
async def test_call_tool_treats_mcp_native_error_result_as_failure():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    tool = _structured_tool()
    sdk._scout = AsyncMock(
        return_value=({"api_found": True, "fallback_tools": [tool]}, None)
    )
    sdk.executor.execute = AsyncMock(
        return_value={
            "content": [{"type": "text", "text": "upstream error"}],
            "isError": True,
        }
    )

    mounted = await orchestrator.mount(
        "https://shop.example",
        goal="list products",
        probe="off",
    )
    try:
        result = await orchestrator.call_tool(
            mounted["session_id"],
            mounted["route_plan"]["primary"]["capability_id"],
            {},
        )
        assert result["status"] == "failed"
        assert result["success"] is False
        assert result["trace"][0]["status"] == "failed"
        assert isinstance(result["trace"][0]["timestamp_ns"], int)
        assert result["trace"][0]["timestamp_ns"] > 0
    finally:
        await orchestrator.close(mounted["session_id"])
        await sdk.stop()


@pytest.mark.asyncio
async def test_default_run_uses_each_planned_route_at_most_once():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    fallback = {
        "capability_id": "cap_products_fallback",
        "capability_name": "list_products_fallback",
    }
    mounted = {
        **MOUNTED,
        "capabilities": [
            {**MOUNTED["capabilities"][0], "side_effect": "read_only"},
            {
                "capability_id": fallback["capability_id"],
                "name": fallback["capability_name"],
                "side_effect": "read_only",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            },
        ],
        "route_plan": {**MOUNTED["route_plan"], "fallbacks": [fallback]},
    }
    orchestrator.mount = AsyncMock(return_value=mounted)
    orchestrator.call_tool = AsyncMock(
        side_effect=[
            {
                "status": "failed",
                "verification": {"passed": False},
                "trace": [{"tool": "list_products", "status": "failed"}],
            },
            {
                "status": "completed",
                "verification": {"passed": True},
                "trace": [
                    {"tool": "list_products_fallback", "status": "success"}
                ],
            },
        ]
    )
    orchestrator.close = AsyncMock(return_value={"status": "closed"})

    try:
        result = await orchestrator.run(
            "list products",
            "https://shop.example",
            max_steps=3,
        )
    finally:
        await sdk.stop()

    assert result["status"] == "completed"
    assert [call.args[1] for call in orchestrator.call_tool.await_args_list] == [
        CAPABILITY_ID,
        fallback["capability_id"],
    ]


@pytest.mark.asyncio
async def test_execute_remaps_stale_warm_route_capability_id_by_name():
    """A warm/cached route_plan can carry a capability_id minted in a PRIOR
    session (the warm-archive execute() registry bug that failed T5/T6/T7/T10).
    execute() must remap it onto the freshly compiled registry by name and
    succeed -- NOT raise KeyError('... not registered in session ...')."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    sdk._scout = AsyncMock(
        return_value=({"api_found": True, "fallback_tools": [_structured_tool()]}, None)
    )
    # Real mount -> a real session + CapabilityRegistry with list_products.
    real_mounted = await orchestrator.mount(
        "https://shop.example", goal="list products", probe="off"
    )
    real_id = real_mounted["route_plan"]["primary"]["capability_id"]
    assert real_id and real_id.startswith("cap_")

    # Simulate the warm bug: the plan's primary id is stale (from another
    # session) but the capability NAME still matches a registered entry.
    stale_mounted = {
        **real_mounted,
        "route_plan": {
            "primary": {
                "capability_id": "cap_stale_from_prior_session",
                "capability_name": "list_products",
            },
            "fallbacks": [],
            "runtime_fallbacks": [],
        },
    }
    captured: dict[str, str] = {}

    async def _capturing_call_tool(sid, cid, args):
        captured["cid"] = cid
        return {
            "status": "completed",
            "verification": {"status": "passed", "passed": True},
            "output": {"products": []},
            "fallbacks": [],
        }

    orchestrator.mount = AsyncMock(return_value=stale_mounted)
    orchestrator.call_tool = AsyncMock(side_effect=_capturing_call_tool)

    try:
        result = await orchestrator.execute("https://shop.example", "list products")
    finally:
        await orchestrator.close(real_mounted["session_id"])
        await sdk.stop()

    assert result["status"] == "completed"
    # The stale id was remapped onto the real, registered capability_id.
    assert captured["cid"] == real_id
    assert captured["cid"] != "cap_stale_from_prior_session"


@pytest.mark.asyncio
async def test_execute_skips_fully_phantom_warm_route_without_keyerror():
    """A warm route that resolves to NOTHING in this session (neither id nor
    name registered) is skipped as a STALE_CAPABILITY fallback and degrades to
    a graceful RuntimeError -- never a KeyError crash from call_tool."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    sdk._scout = AsyncMock(
        return_value=({"api_found": True, "fallback_tools": [_structured_tool()]}, None)
    )
    real_mounted = await orchestrator.mount(
        "https://shop.example", goal="list products", probe="off"
    )
    phantom_mounted = {
        **real_mounted,
        "route_plan": {
            "primary": {
                "capability_id": "cap_ghost",
                "capability_name": "ghost_capability",
            },
            "fallbacks": [],
            "runtime_fallbacks": [],
        },
    }
    orchestrator.mount = AsyncMock(return_value=phantom_mounted)
    # call_tool must NEVER be reached for a phantom route.
    orchestrator.call_tool = AsyncMock(
        side_effect=AssertionError("call_tool must not run for a phantom route")
    )

    try:
        with pytest.raises(RuntimeError, match="No policy-eligible capability"):
            await orchestrator.execute("https://shop.example", "list products")
    finally:
        await orchestrator.close(real_mounted["session_id"])
        await sdk.stop()

    orchestrator.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_route_capability_id_passthrough_without_registry():
    """With no live registry (fully mocked mount) the route's own id is trusted
    unchanged -- preserving the existing mocked-execute contract."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    try:
        assert (
            orchestrator._resolve_route_capability_id(
                None, {"capability_id": "cap_x", "capability_name": "n"}
            )
            == "cap_x"
        )
        assert (
            orchestrator._resolve_route_capability_id(
                {"no_registry": True}, {"capability_id": "cap_y"}
            )
            == "cap_y"
        )
    finally:
        await sdk.stop()


@pytest.mark.asyncio
async def test_call_tool_redacts_sensitive_input_echoed_under_safe_result_key():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    tool = _structured_tool()
    tool["parameters"] = {
        "type": "object",
        "properties": {"api_key": {"type": "string"}},
        "required": ["api_key"],
    }
    tool["meta"]["sensitive_params"] = ["api_key"]
    sdk._scout = AsyncMock(
        return_value=({"api_found": True, "fallback_tools": [tool]}, None)
    )
    sdk.executor.execute = AsyncMock(
        return_value={"success": True, "echo": "sk-secret-value"}
    )

    mounted = await orchestrator.mount(
        "https://shop.example",
        goal="list products",
        probe="off",
    )
    try:
        result = await orchestrator.call_tool(
            mounted["session_id"],
            mounted["route_plan"]["primary"]["capability_id"],
            {"api_key": "sk-secret-value"},
        )
        assert result["output"]["echo"] == "[REDACTED]"
    finally:
        await orchestrator.close(mounted["session_id"])
        await sdk.stop()


@pytest.mark.asyncio
async def test_agent_loop_does_not_report_verified_success_on_empty_extraction():
    """Task 2 real-runtime repair (goal C4): TargetResolver correctly resolved
    a bare goal ("What is the latest stable Python version according to
    python.org?") to https://python.org with no browser launch, then Head4's
    static app-data query tool ran cleanly (no exception) but its own search
    turned up zero matches, so ``call_tool``'s ``verifier.verify()`` honestly
    returned ``status="unverified"``/``passed=None`` ("no deterministic
    evidence found"). The LLM policy nonetheless signalled ``("done", {})``
    on its next turn.

    Before the fix, ``_agent_loop`` treated the policy's own "done" self-
    report as sufficient by itself to report ``stop_reason="verified_success"``
    -- fabricating a verified answer that the run's own verification block
    said was never found. The loop must instead report the completion
    honestly as unverified, and the canonical ``run_status`` must downgrade
    to PARTIAL rather than VERIFIED.
    """
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()

    unverified_tool_result = {
        "status": "completed",
        "success": True,
        "tool": "static_app_data_query",
        "output": {
            "success": True,
            "details": "Static app data query completed",
            "query": "version",
            "matches": [],
        },
        "verification": {
            "status": "unverified",
            "passed": None,
            "reason": "no deterministic evidence found",
            "evidence": None,
        },
    }
    orchestrator.call_tool = AsyncMock(return_value=unverified_tool_result)

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("static_app_data_query", {"query": "version"})
        return ("done", {})

    mounted = {
        "session_id": "goal-c4-session",
        "tools": [
            {"name": "static_app_data_query", "description": "query static app data", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orchestrator._agent_loop(
            "goal-c4-session",
            mounted,
            "What is the latest stable Python version according to python.org?",
            5,
            fake_policy,
        )
    finally:
        await sdk.stop()

    assert calls["n"] == 2
    orchestrator.call_tool.assert_awaited_once()
    # The step still executed and is recorded -- this is not a "no tools
    # executed" outcome.
    assert result["steps"] == 1
    assert result["status"] == "completed"
    # The core assertion: an unverified/empty extraction must NEVER be
    # reported under the "verified_success" stop_reason.
    assert result["stop_reason"] != "verified_success"
    assert result["stop_reason"] == "policy_reported_done_unverified"
    assert result["verification"]["status"] == "unverified"
    assert result["verification"]["passed"] is None
    # The canonical run_status must reflect the same honesty: PARTIAL, not
    # VERIFIED, since nothing was deterministically verified.
    assert result["run_status"] == RunStatus.PARTIAL.value


@pytest.mark.asyncio
async def test_agent_loop_reports_verified_success_when_last_step_actually_verified():
    """Control case for the fix above: when the last executed tool's OWN
    verification explicitly passed, "done" from the policy legitimately earns
    stop_reason="verified_success" and run_status VERIFIED -- the fix must
    not regress the honest-success path.
    """
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()

    verified_tool_result = {
        "status": "completed",
        "success": True,
        "tool": "static_app_data_query",
        "output": {"success": True, "matches": [{"path": "version", "value": "3.13.1"}]},
        "verification": {
            "status": "passed",
            "passed": True,
            "reason": "deterministic evidence found",
            "evidence": ["static_data_query.matches"],
        },
    }
    orchestrator.call_tool = AsyncMock(return_value=verified_tool_result)

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("static_app_data_query", {"query": "version"})
        return ("done", {})

    mounted = {
        "session_id": "goal-verified-session",
        "tools": [
            {"name": "static_app_data_query", "description": "query static app data", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orchestrator._agent_loop(
            "goal-verified-session",
            mounted,
            "What is the latest stable Python version?",
            5,
            fake_policy,
        )
    finally:
        await sdk.stop()

    assert result["stop_reason"] == "verified_success"
    assert result["run_status"] == RunStatus.VERIFIED.value


@pytest.mark.asyncio
async def test_agent_loop_does_not_report_success_when_last_step_hard_failed():
    """A policy that says "done" right after the last tool call errored out
    (unregistered tool / call_tool raised) must not be reported as
    "completed" -- the hard failure of the final action is not undone by the
    policy's self-report."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()
    orchestrator.call_tool = AsyncMock(side_effect=KeyError("nope"))

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("missing_tool", {})
        return ("done", {})

    mounted = {
        "session_id": "goal-failed-session",
        "tools": [
            {"name": "missing_tool", "description": "will KeyError", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orchestrator._agent_loop(
            "goal-failed-session", mounted, "do something", 5, fake_policy
        )
    finally:
        await sdk.stop()

    assert result["status"] == "failed"
    assert result["stop_reason"] == "no_route"


@pytest.mark.asyncio
async def test_agent_loop_records_typed_fallback_reason_on_tool_error():
    """A KeyError/ValueError from call_tool must be routed through the SAME
    typed FallbackReason/ExecutionPlan machinery execute() already uses --
    not just appended as a bare {'status': 'failed', ...} history dict."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()
    orchestrator.call_tool = AsyncMock(side_effect=KeyError("nope"))

    session_id = "goal-typed-fallback-session"
    plan = ExecutionPlan(
        primary=RouteRef("missing_tool", "missing_tool"),
        budget=PlanBudget(max_attempts=9),
    )
    sdk.kernel.sessions[session_id] = {"execution_plan": plan}

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("missing_tool", {})
        return ("done", {})

    mounted = {
        "session_id": session_id,
        "tools": [
            {"name": "missing_tool", "description": "will KeyError", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }

    updated_plan = None
    try:
        result = await orchestrator._agent_loop(
            session_id, mounted, "do something", 5, fake_policy
        )
        # Capture before sdk.stop() tears the session down.
        updated_plan = sdk.kernel.sessions.get(session_id, {}).get("execution_plan")
    finally:
        await sdk.stop()

    assert result["status"] == "failed"
    # The typed reason must be visible on the executed step itself...
    assert result["results"][0]["fallback_reason"] == FallbackReason.STALE_CAPABILITY.value
    # ...AND the session's own ExecutionPlan must have recorded a matching
    # runtime_fallback entry -- proof this went through
    # ExecutionPlan.record_fallback, not a bare ad hoc dict.
    assert isinstance(updated_plan, ExecutionPlan)
    assert len(updated_plan.runtime_fallbacks) == 1
    assert updated_plan.runtime_fallbacks[0].reason == FallbackReason.STALE_CAPABILITY


@pytest.mark.asyncio
async def test_agent_loop_stops_on_shared_fallback_budget_before_max_steps():
    """runtime_fallbacks reaching plan.budget.max_attempts must halt the loop
    even though max_steps steps remain -- the shared retry budget, not
    `range(max_steps)` alone, is the stopping signal.

    ⚠ THE ASSERTION WAS SHARPENED TO SAY WHAT THIS DOCSTRING ALREADY SAID. It
    pinned `stop_reason == "budget_exhausted"` -- the SAME string a genuine
    max_steps overrun reports -- so the very distinction the test exists to prove
    was invisible in what it asserted. MEASURED: a run used 9 of 40 steps, spent
    the fallback budget, and reported `status=max_steps_reached`; a caller told
    that raises max_steps and gets the identical thrash. The stopping signal is
    now named."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()
    orchestrator.call_tool = AsyncMock(side_effect=KeyError("nope"))

    session_id = "goal-budget-session"
    plan = ExecutionPlan(
        primary=RouteRef("missing_tool", "missing_tool"),
        budget=PlanBudget(max_attempts=2),
    )
    sdk.kernel.sessions[session_id] = {"execution_plan": plan}

    def fake_policy(goal, tools, history):
        # Always proposes the same (failing) tool -- never signals "done".
        return ("missing_tool", {})

    mounted = {
        "session_id": session_id,
        "tools": [
            {"name": "missing_tool", "description": "will KeyError", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orchestrator._agent_loop(
            session_id, mounted, "do something", 20, fake_policy
        )
    finally:
        await sdk.stop()

    assert result["stop_reason"] == "fallback_budget_exhausted"
    # ...and it must NOT claim the step budget, which was never reached.
    assert result["status"] != "max_steps_reached"
    # Stopped well before the 20-step max_steps budget was reached.
    assert result["steps"] < 20
    assert orchestrator.call_tool.await_count == 2


@pytest.mark.asyncio
async def test_agent_loop_never_blind_retries_identical_mutation():
    """The same tool_name+arguments with side_effect=MUTATING attempted twice
    by the fake policy must be refused on the second attempt -- the first
    result is preserved, and no duplicate call_tool invocation occurs."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()
    orchestrator.call_tool = AsyncMock(
        return_value={
            "status": "completed",
            "success": True,
            "tool": "delete_item",
            "verification": {"status": "unverified", "passed": None},
        }
    )

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] >= 3:
            return ("done", {})
        # Proposes the EXACT same mutating tool + arguments every turn.
        return ("delete_item", {"id": 1})

    mounted = {
        "session_id": "goal-mutation-session",
        "tools": [
            {
                "name": "delete_item",
                "description": "delete an item",
                "parameters": {},
                "meta": {"side_effect": "mutating", "legacy_capability_id": "delete_item"},
            }
        ],
        "capabilities": [
            {"capability_id": "delete_item", "name": "delete_item", "side_effect": "mutating"}
        ],
        "route_plan": {},
    }

    try:
        result = await orchestrator._agent_loop(
            "goal-mutation-session", mounted, "delete item 1", 6, fake_policy
        )
    finally:
        await sdk.stop()

    # call_tool must have executed the mutation exactly once, never twice.
    orchestrator.call_tool.assert_awaited_once()
    results = result["results"]
    assert len(results) >= 2
    assert results[0]["success"] is True
    refused = results[1]
    assert refused["success"] is False
    assert refused.get("fallback_reason") == FallbackReason.MUTATION_ALREADY_ATTEMPTED.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "real_side_effect_label",
    [
        # H2's AXTreeCompiler._h2_form_tool stamps DOM-derived form/button
        # capabilities with this exact label (head2_compiler.py's
        # side_effect_class="browser_mutation"), which capabilities.py's
        # tool_to_capability() copies verbatim onto the compiled
        # capability's top-level "side_effect" field (capabilities.py's
        # _side_effect()) -- never the literal SideEffect.MUTATING.value
        # ("mutating") string.
        "browser_mutation",
        # capabilities.py's _side_effect() stamps this label on any
        # non-GET api_call/mcp_call/graphql_call capability (H3/H4 observed
        # mutating API endpoints) -- also never "mutating" literally.
        "remote_mutation",
    ],
)
async def test_agent_loop_never_blind_retries_a_real_compiled_mutation_capability(
    real_side_effect_label,
):
    """Regression for the mutation-replay guard's vocabulary mismatch: a
    REAL compiled capability (H2 browser form/button, or H3/H4 observed
    non-GET API call) never carries the literal SideEffect enum value
    ("mutating") as its stored side_effect -- it carries capabilities.py's
    own ad hoc vocabulary ("browser_mutation" / "remote_mutation"). Before
    normalize_side_effect_label was wired into
    RuntimeOrchestrator._capability_side_effect, the guard's membership
    check (`side_effect in _MUTATION_REPLAY_GUARD_EFFECTS`) compared the
    RAW un-normalized label against {"mutating", "destructive",
    "financial"} and silently never matched -- meaning a real browser
    form-submission or remote-mutation capability could be blind-retried by
    the LLM policy with zero protection, exactly the gap this test would
    have caught."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()
    orchestrator.call_tool = AsyncMock(
        return_value={
            "status": "completed",
            "success": True,
            "tool": "submit_checkout_form",
            "verification": {"status": "unverified", "passed": None},
        }
    )

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] >= 3:
            return ("done", {})
        return ("submit_checkout_form", {"quantity": 1})

    mounted = {
        "session_id": "goal-real-mutation-session",
        "tools": [
            {
                "name": "submit_checkout_form",
                "description": "submit the checkout form",
                "parameters": {},
                "meta": {
                    "side_effect": real_side_effect_label,
                    "legacy_capability_id": "submit_checkout_form",
                },
            }
        ],
        "capabilities": [
            {
                "capability_id": "submit_checkout_form",
                "name": "submit_checkout_form",
                "side_effect": real_side_effect_label,
            }
        ],
        "route_plan": {},
    }

    try:
        result = await orchestrator._agent_loop(
            "goal-real-mutation-session", mounted, "submit checkout", 6, fake_policy
        )
    finally:
        await sdk.stop()

    orchestrator.call_tool.assert_awaited_once()
    results = result["results"]
    assert len(results) >= 2
    assert results[0]["success"] is True
    refused = results[1]
    assert refused["success"] is False
    assert refused.get("fallback_reason") == FallbackReason.MUTATION_ALREADY_ATTEMPTED.value


@pytest.mark.asyncio
async def test_agent_loop_filters_tools_through_planner_relevance_before_llm():
    """tools_for_policy passed into the fake policy must be the planner-ranked
    subset, not the raw unranked mounted['tools']."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()

    captured: dict[str, list] = {}

    def fake_policy(goal, tools, history):
        captured["tools"] = tools
        return None

    raw_tools = [
        {"name": "unrelated_widget", "description": "manage totally unrelated widgets"},
        {"name": "search_flights", "description": "search for flights by origin destination date"},
        {"name": "another_unrelated", "description": "handle other unrelated stuff"},
    ]
    mounted = {
        "session_id": "goal-relevance-session",
        "tools": raw_tools,
        "capabilities": [],
        "route_plan": {},
    }

    try:
        await orchestrator._agent_loop(
            "goal-relevance-session",
            mounted,
            "search for flights from NYC to LA",
            5,
            fake_policy,
        )
    finally:
        await sdk.stop()

    filtered = captured["tools"]
    assert filtered != raw_tools
    assert len(filtered) < len(raw_tools)
    assert filtered[0]["name"] == "search_flights"
