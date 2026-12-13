"""S4 regression: browser-mount path must ride the kernel FSM spine.

These hermetic tests model the LIVE S4 failure without a real browser:

1. The browser navigation helper (``sdk._execute_browser_navigation``) must
   propagate the ActionExecutor's *typed* failure shape (a
   ``BrowserNavigationError`` carrying the full result dict) instead of
   flattening it into a bare ``RuntimeError(str(error))`` -- so the run
   contract can classify a nav/challenge failure into a typed result.

2. ``sdk._launch`` must drive the kernel FSM ``DISCOVER`` BEFORE it runs the
   H5 navigate action, so the navigate (and its H7 checkpoint) never runs
   while the runtime is still ``CREATED`` (invariant 15).

3. A browser mount must REST at ``LifecycleState.READY`` at mount return, the
   same milestone the structured mount reaches -- not ``EXECUTING``.

4. A ``BrowserNavigationError`` raised while mounting a browser session must
   degrade ``run()`` to a typed blocked/failed result, never an uncaught
   traceback out of ``run()``.

5. A ``BrowserNavigationError`` raised by ``call_tool`` inside ``_agent_loop``
   must be recorded as a typed failed step, not crash the loop.
"""

import importlib
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hydra_aci.action_executor import BrowserNavigationError
from hydra_aci.runtime.fsm import LifecycleState
from hydra_aci.sdk import HydraSDK


@pytest.mark.asyncio
async def test_execute_browser_navigation_raises_typed_error_carrying_payload():
    sdk = HydraSDK()
    try:
        failure = {
            "success": False,
            "status": "failed",
            "error": "cloudflare challenge",
            "fallback_reason": "challenge_required",
            "pending_human": {"kind": "challenge"},
        }
        sdk.executor.execute = AsyncMock(return_value=failure)

        with pytest.raises(BrowserNavigationError) as excinfo:
            await sdk._execute_browser_navigation(
                MagicMock(), "s4-session", "https://blocked.example"
            )

        exc = excinfo.value
        # Backward-compatible: still a RuntimeError so existing
        # ``except RuntimeError`` / ``pytest.raises(RuntimeError)`` seams hold.
        assert isinstance(exc, RuntimeError)
        assert exc.result["fallback_reason"] == "challenge_required"
        assert exc.result["pending_human"] == {"kind": "challenge"}
        assert exc.fallback_reason == "challenge_required"
        assert "cloudflare challenge" in str(exc)
    finally:
        await sdk.stop()


class _FakeEnclave:
    def __init__(self, page):
        self._page = page
        self.page = page

    async def start(self, **_kwargs):
        return self._page

    async def close(self):
        return None

    def get_fingerprint_report(self):
        return None

    async def check_navigation_allowed(self, _url):
        return True


@pytest.mark.asyncio
async def test_launch_applies_discover_before_navigation_invariant_15():
    sdk = HydraSDK()
    try:
        page = MagicMock()
        enclave = _FakeEnclave(page)
        seen_states = []

        async def record_execute(*_args, **_kwargs):
            runtime = sdk.kernel.sessions["s4-launch"]["runtime"]
            seen_states.append(runtime.snapshot().state)
            return {"success": True}

        sdk.executor.execute = AsyncMock(side_effect=record_execute)
        parsed = urllib.parse.urlparse("https://shop.example")

        with patch("hydra_aci.kernel.BrowserEnclave", return_value=enclave):
            await sdk._launch(
                "s4-launch",
                "https://shop.example",
                "list products",
                "stealth",
                None,
                None,
                None,
                None,
                parsed,
            )

        # The navigate action must have run AFTER DISCOVER -- never at CREATED.
        assert seen_states == [LifecycleState.DISCOVERING]
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_browser_mount_rests_at_ready():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    sdk._scout = AsyncMock(return_value=({"api_found": False, "fallback_tools": []}, None))
    orchestrator._a3_direct_fetch_tools = AsyncMock(return_value=[])

    async def fake_launch(session_id, target, goal, mode, *args, **kwargs):
        session = await sdk.kernel.create_session(session_id, target, goal, mode)
        context = kwargs.get("context")
        if context is not None:
            context.mark_browser_launched(True)
            session["execution_context"] = context
        session["enclave"] = AsyncMock()
        session["sniffer"] = MagicMock(get_endpoints=MagicMock(return_value=[]))
        session["camouflage"] = MagicMock()
        return session, MagicMock()

    async def fake_compile(session_id, domain, api_results):
        session = sdk.kernel.sessions[session_id]
        session["jit_tools"] = [{"name": "browser_action", "description": "act"}]
        session["capabilities"] = []
        session["route_plan"] = {}

    try:
        with patch.object(sdk, "_launch", AsyncMock(side_effect=fake_launch)), \
             patch.object(sdk, "_compile", AsyncMock(side_effect=fake_compile)):
            result = await orchestrator.mount(
                "https://shop.example",
                goal="click the buy button",
                probe="off",
            )

        assert result["browser_launched"] is True
        session_id = result["session_id"]
        runtime = sdk.kernel.sessions[session_id]["runtime"]
        assert runtime.snapshot().state is LifecycleState.READY
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_run_degrades_browser_nav_failure_to_typed_result():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    sdk._scout = AsyncMock(return_value=({"api_found": False, "fallback_tools": []}, None))
    orchestrator._a3_direct_fetch_tools = AsyncMock(return_value=[])
    sdk._mount_legacy = AsyncMock(
        side_effect=BrowserNavigationError(
            {
                "success": False,
                "status": "failed",
                "error": "navigation blocked",
                "fallback_reason": "challenge_required",
            }
        )
    )

    try:
        result = await orchestrator.run(
            "click the buy button",
            target="https://shop.example",
            max_steps=3,
        )
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()

    assert result["status"] in {"failed", "blocked"}
    assert result["stop_reason"] == "challenge_required"
    assert result["browser_launched"] is True


@pytest.mark.asyncio
async def test_agent_loop_records_browser_nav_error_as_typed_fallback():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()
    orchestrator.call_tool = AsyncMock(
        side_effect=BrowserNavigationError(
            {
                "success": False,
                "status": "failed",
                "error": "navigation blocked",
                "fallback_reason": "challenge_required",
            }
        )
    )

    session_id = "s4-agent-loop-session"
    sdk.kernel.sessions[session_id] = {}

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("browser_action", {})
        return ("done", {})

    mounted = {
        "session_id": session_id,
        "tools": [{"name": "browser_action", "description": "act", "parameters": {}}],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orchestrator._agent_loop(
            session_id, mounted, "do something", 5, fake_policy
        )
    finally:
        await sdk.stop()

    assert result["status"] == "failed"
    assert result["results"][0]["fallback_reason"] == "challenge_required"
