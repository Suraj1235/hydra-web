"""WS4c: id_click reachability — a numbered visual mark becomes clickable.

Three pieces: (1) a visual_mark call persists the element map on the session;
(2) while that map exists, the agent loop surfaces a synthesized
click_marked_element tool (and drops it on a page-changing action); (3)
call_tool dispatches click_marked_element to the id_click action via the
executor with the session's REAL page (so _prepare_h5 injects the camouflage
_id_click requires).
"""
from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from hydra_aci.sdk import HydraSDK


def _make_orch(sdk):
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    o = mod.RuntimeOrchestrator(sdk)
    o.close = AsyncMock(return_value={"status": "closed"})
    return o


def _step(*, tool, action="", output=None):
    return {
        "status": "completed",
        "success": True,
        "tool": tool,
        "tool_name": tool,
        "trace": [{"action": action, "tool": tool}] if action else [],
        "output": output if output is not None else {"content": f"{tool} result"},
        "verification": {"status": "passed", "passed": True},
    }


async def _run(orch, sid, mounted, goal, policy, max_steps=6):
    return await orch._agent_loop(sid, mounted, goal, max_steps, policy)


# --- (1) persist ------------------------------------------------------------

@pytest.mark.asyncio
async def test_visual_mark_persists_element_map_on_session(monkeypatch):
    sdk = HydraSDK()
    ex = sdk.executor
    sdk.kernel.sessions["s"] = {"session_id": "s"}
    # Reach the visual_mark branch cleanly: stub the gates to pass and the mark
    # itself to return a known map.
    monkeypatch.setattr(ex, "authorize", lambda *a, **k: ("read", MagicMock(allowed=True)))
    monkeypatch.setattr(ex, "_prepare_h5", lambda action, sid, meta, ctx: (True, meta, None))
    monkeypatch.setattr(ex, "_run_h7_checkpoint", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr(ex, "_get_execution_context", lambda sid: None)
    monkeypatch.setattr(
        ex, "_visual_mark",
        AsyncMock(return_value={"success": True, "details": "marked", "element_map": {"1": "Buy now", "2": "Cart"}}),
    )
    result = await ex.execute(MagicMock(), {"action": "visual_mark"}, {}, "s")
    assert result["success"]
    assert sdk.kernel.sessions["s"]["_last_element_map"] == {"1": "Buy now", "2": "Cart"}


@pytest.mark.asyncio
async def test_visual_mark_reports_control_metadata_for_duplicate_labels():
    playwright_api = pytest.importorskip("playwright.async_api")
    from hydra_aci.action_executor import JS_VISUAL_MARK

    try:
        playwright = await playwright_api.async_playwright().start()
        browser = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - optional browser binary
        pytest.skip(f"Playwright Chromium is not provisioned: {exc}")

    try:
        page = await browser.new_page()
        await page.set_content(
            """
            <a href="/compress_pdf?code=reset-secret&X-Amz-Signature=signed-secret"
               style="display:block;width:120px;height:30px">
              COMPRESS PDF
            </a>
            <button type="button" style="display:block;width:120px;height:30px">
              Compress PDF
            </button>
            <input type="password" aria-label="Password" value="password-secret-123"
                   style="display:block;width:120px;height:30px">
            <input type="text" placeholder="One-time code" value="otp-secret-456"
                   style="display:block;width:120px;height:30px">
            """
        )
        mapping = await page.evaluate(JS_VISUAL_MARK)
        matches = [item for item in mapping.values() if item["label"].lower() == "compress pdf"]

        assert {item["tag"] for item in matches} == {"a", "button"}
        assert any(item.get("has_href") is True for item in matches)
        assert all("href" not in item for item in matches)
        assert "reset-secret" not in str(mapping)
        assert "signed-secret" not in str(mapping)
        assert "password-secret-123" not in str(mapping)
        assert "otp-secret-456" not in str(mapping)
        assert any(item.get("type") == "button" for item in matches)
    finally:
        await browser.close()
        await playwright.stop()


# --- (3) dispatch bypass ----------------------------------------------------

@pytest.mark.asyncio
async def test_call_tool_bypass_dispatches_click_marked_element_as_id_click():
    from hydra_aci.runtime.registry import CapabilityRegistry

    sdk = HydraSDK()
    orch = _make_orch(sdk)
    page = MagicMock()
    enclave = MagicMock()
    enclave.page = page
    sdk.kernel.sessions["s"] = {
        "session_id": "s", "target": "https://x", "goal": "g",
        "enclave": enclave, "capability_registry": CapabilityRegistry.build([]),
    }
    sdk.executor.execute = AsyncMock(return_value={"success": True, "details": "clicked"})

    result = await orch.call_tool("s", "click_marked_element", {"id": 3})

    sdk.executor.execute.assert_awaited_once()
    call = sdk.executor.execute.await_args
    assert call.args[0] is page, "id_click must get the session's REAL page (not None)"
    assert call.args[1] == {"action": "id_click"}
    assert call.args[2] == {"id": 3}
    assert result["success"]
    assert result["trace"][0]["tool"] == "click_marked_element"
    assert result["trace"][0]["action"] == "id_click"
    assert result["trace"][0]["args"] == {"id": 3}


@pytest.mark.asyncio
async def test_call_tool_threads_marked_control_label_into_id_click():
    from hydra_aci.runtime.registry import CapabilityRegistry

    sdk = HydraSDK()
    orch = _make_orch(sdk)
    enclave = MagicMock()
    enclave.page = MagicMock()
    transfer = MagicMock()
    sdk.kernel.sessions["s"] = {
        "session_id": "s",
        "target": "https://x",
        "goal": "click Compress PDF",
        "enclave": enclave,
        "capability_registry": CapabilityRegistry.build([]),
        "_last_element_map": {
            "3": {"label": "Compress PDF", "tag": "button"},
        },
        "_next_trace_index": 7,
        "file_transfer": transfer,
    }
    sdk.executor.execute = AsyncMock(
        return_value={"success": True, "details": "clicked"}
    )

    result = await orch.call_tool("s", "click_marked_element", {"id": 3})

    call = sdk.executor.execute.await_args
    assert call.args[1] == {"action": "id_click", "target_name": "Compress PDF"}
    assert call.args[2] == {"id": 3}
    transfer.set_active_trace.assert_called_once()
    assert transfer.set_active_trace.call_args.args[0] == 7
    started_at_ns = transfer.set_active_trace.call_args.args[1]
    assert isinstance(started_at_ns, int) and started_at_ns > 0
    assert result["trace"][0]["timestamp_ns"] == started_at_ns


@pytest.mark.asyncio
async def test_call_tool_id_click_uses_kernel_lifecycle_and_syncs_catalog():
    from hydra_aci.runtime.fsm import LifecycleEvent, LifecycleState
    from hydra_aci.runtime.registry import CapabilityRegistry

    sdk = HydraSDK()
    orch = _make_orch(sdk)
    enclave = MagicMock()
    enclave.page = MagicMock()
    state = {"value": LifecycleState.READY}
    runtime = MagicMock()
    runtime.snapshot.side_effect = lambda: SimpleNamespace(state=state["value"])

    async def apply_event(session_id, event, **kwargs):
        assert session_id == "s"
        state["value"] = {
            LifecycleEvent.EXECUTE: LifecycleState.EXECUTING,
            LifecycleEvent.VERIFY: LifecycleState.VERIFYING,
            LifecycleEvent.READY: LifecycleState.READY,
        }[event]
        return state["value"]

    sdk.kernel.apply_event = AsyncMock(side_effect=apply_event)
    sdk._sync_session_capabilities = MagicMock()
    sdk.kernel.sessions["s"] = {
        "session_id": "s",
        "target": "https://x",
        "goal": "click Checkout",
        "enclave": enclave,
        "runtime": runtime,
        "capability_registry": CapabilityRegistry.build([]),
        "_last_element_map": {"3": {"label": "Checkout", "tag": "button"}},
    }
    sdk.executor.execute = AsyncMock(
        return_value={"success": True, "details": "clicked"}
    )

    result = await orch.call_tool("s", "click_marked_element", {"id": 3})

    assert result["success"] is True
    assert [call.args[1] for call in sdk.kernel.apply_event.await_args_list] == [
        LifecycleEvent.EXECUTE,
        LifecycleEvent.VERIFY,
        LifecycleEvent.READY,
    ]
    assert state["value"] is LifecycleState.READY
    sdk._sync_session_capabilities.assert_called_once_with("s")


# --- (2) loop surfacing + nav invalidation ----------------------------------

def _mounted_with_mark():
    mark_tool = {"name": "mark_visual_elements", "description": "draw numbered boxes",
                 "parameters": {}, "meta": {"action": "visual_mark"}}
    return {
        "session_id": "s",
        "browser_launched": True,
        "tools": [mark_tool],
        "capabilities": [],
        "route_plan": {},
    }, mark_tool


@pytest.mark.asyncio
async def test_click_marked_element_surfaced_after_visual_mark():
    sdk = HydraSDK()
    orch = _make_orch(sdk)
    orch.sdk.refresh_schemas = AsyncMock()
    mounted, mark_tool = _mounted_with_mark()
    # the session's seed tools drive the lockstep resync each turn
    sdk.kernel.sessions["s"] = {"session_id": "s", "_registry_seed_tools": [mark_tool]}

    async def fake_call_tool(session_id, tool_name, arguments):
        # simulate the executor persisting the element map on a visual_mark
        sdk.kernel.sessions[session_id]["_last_element_map"] = {"1": "Buy now"}
        return _step(tool=tool_name, action="visual_mark", output={"content": "marked"})

    orch.call_tool = fake_call_tool
    seen = []
    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        seen.append([t.get("name") for t in tools])
        if calls["n"] == 1:
            return ("mark_visual_elements", {})
        return ("done", {})  # action goal, non-value -> accepted, no bounce

    await _run(orch, "s", mounted, "mark the page and click the buy button", fake_policy)

    # Turn 1 saw only the mark tool; turn 2 (after visual_mark set the map) must
    # see the synthesized click_marked_element tool.
    assert "click_marked_element" not in seen[0]
    assert "click_marked_element" in seen[1], f"tool not surfaced after visual_mark: {seen}"


@pytest.mark.asyncio
async def test_click_marked_element_dropped_after_navigation():
    sdk = HydraSDK()
    orch = _make_orch(sdk)
    orch.sdk.refresh_schemas = AsyncMock()
    mounted, mark_tool = _mounted_with_mark()
    nav_tool = {"name": "navigate", "description": "go", "parameters": {}, "meta": {"action": "navigate"}}
    sdk.kernel.sessions["s"] = {"session_id": "s", "_registry_seed_tools": [mark_tool, nav_tool]}

    async def fake_call_tool(session_id, tool_name, arguments):
        sess = sdk.kernel.sessions[session_id]
        if tool_name == "mark_visual_elements":
            sess["_last_element_map"] = {"1": "Buy now"}
            return _step(tool=tool_name, action="visual_mark")
        return _step(tool=tool_name, action="navigate")  # nav-class -> should invalidate

    orch.call_tool = fake_call_tool
    seen = []
    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        seen.append([t.get("name") for t in tools])
        if calls["n"] == 1:
            return ("mark_visual_elements", {})
        if calls["n"] == 2:
            return ("navigate", {"url": "https://x/next"})
        return ("done", {})

    await _run(orch, "s", mounted, "mark, then navigate to the next page", fake_policy)

    assert "click_marked_element" in seen[1], "should be present after visual_mark"
    # after the navigate (turn 2), the element map is popped -> tool gone on turn 3
    assert "click_marked_element" not in seen[2], f"nav did not drop the mark tool: {seen}"
    assert sdk.kernel.sessions["s"].get("_last_element_map") in (None, {})
