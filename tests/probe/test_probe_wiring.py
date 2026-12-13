"""Task 8 Wave 3: wiring tests for ``run_probe_loop`` on the real runtime
surfaces (``HydraOrchestrator.mount`` / ``HydraSDK.mount`` / ``HydraSDK.probe``
/ ``HydraSDK.call_tool``).

Wave 2 proved ``run_probe_loop`` itself works in isolation
(``tests/probe/test_probe_loop.py``, ``tests/probe/test_probe_acceptance.py``).
These tests prove it is actually *reachable* from the product surfaces, and
that a capability it promotes is immediately executable through the ordinary
``call_tool``/``execute``/``run`` path -- with no further browser action --
exactly like any other H1-H4 discovered capability.

Hermetic throughout: ``sdk._launch``/``sdk._compile`` are stubbed (the same
pattern already used by
``tests/test_sdk.py::test_export_dynamic_tools_rejects_cache_when_h8_capability_fingerprint_drifted``)
so no real Playwright browser is ever launched; the promoted capability's
compile-time replay verification targets a real local
``benchmarks.refapp.server.ReferenceApp`` instance (loopback-only, ephemeral
port), matching ``tests/probe/test_probe_acceptance.py``.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
import unittest.mock as mock

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.egress import EgressGrant, EgressPolicy
from hydra_aci.sdk import HydraSDK

from tests.probe.xhr_fixture import FakePage


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class _FakeEnclave:
    """Enclave double that actually clears ``.page`` on close/stop, so a
    post-suspend execution can be proven to run with no live page -- unlike
    a bare ``Mock``, whose attributes never change on their own."""

    def __init__(self, page):
        self.page = page

    async def close(self):
        self.page = None

    async def stop(self):
        self.page = None


def _structured_discovery() -> dict:
    tool = {
        "name": "list_products",
        "description": "List products from the public catalog",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://shop.example/api/products",
            "source_type": "openapi",
        },
    }
    return {"api_found": True, "fallback_tools": [tool]}


@pytest.mark.asyncio
async def test_structured_discovery_mount_never_launches_browser_or_probe_loop():
    """A sufficient structured route must still stop with no browser -- and
    must never even reach ``run_probe_loop``, per Task 8's hard constraint
    that the canonical structured-first behavior stays intact."""

    sdk = HydraSDK()
    sdk._scout = mock.AsyncMock(return_value=(_structured_discovery(), None))

    try:
        with mock.patch("hydra_aci.sdk.run_probe_loop") as run_probe_loop_mock, \
             mock.patch.object(sdk, "_launch") as launch_mock:
            mounted = await sdk.mount(
                "https://shop.example", goal="list products", probe="auto"
            )

        run_probe_loop_mock.assert_not_called()
        launch_mock.assert_not_called()
        assert mounted["browser_launched"] is False
        assert mounted["status"] == "mounted"
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_insufficient_structured_mount_drives_the_real_probe_loop():
    """When structured discovery is empty, ``mount()`` must fall through to
    the browser and actually *iterate* ``run_probe_loop`` -- not merely take
    a single ``probe_site`` decision snapshot. A multi-step trace with a
    ``navigate`` action is the signature only the live loop produces."""

    sdk = HydraSDK()
    sdk._scout = mock.AsyncMock(return_value=({"api_found": False}, None))

    async def fake_launch(session_id, target, goal, mode, *args, **kwargs):
        session = await sdk.kernel.create_session(session_id, target, goal, mode)
        context = kwargs.get("context")
        if context is not None:
            context.mark_browser_launched(True)
        page = FakePage(url=f"{target}/app")
        session["enclave"] = _FakeEnclave(page)
        session["page"] = page
        session["execution_context"] = context
        # Task 0: navigation now fails closed with no raw page.goto escape
        # hatch (see hydra_aci/probe.py::_perform_navigate) -- exercise the
        # sanctioned test-only seam so this hermetic double can still take
        # its one bounded navigate step, exactly as a real H5
        # BiometricCamouflage.human_navigate would (but with no real browser
        # effect), rather than the old silent do-nothing fallback.
        session["_probe_navigate"] = lambda: None
        return session, page

    async def fake_compile(session_id, domain, api_results):
        session = sdk.kernel.sessions[session_id]
        session["jit_tools"] = []
        session["capabilities"] = []
        session["route_plan"] = {"route": None}
        session["head_capabilities"] = []

    try:
        with mock.patch.object(sdk, "_launch", mock.AsyncMock(side_effect=fake_launch)), \
             mock.patch.object(sdk, "_compile", mock.AsyncMock(side_effect=fake_compile)):
            mounted = await sdk.mount(
                "https://unknown-spa.example", goal="explore", probe="auto"
            )

        assert mounted["browser_launched"] is True
        probe_result = mounted.get("probe_result") or {}
        trace = probe_result.get("trace") or []
        actions = {step.get("action") for step in trace if isinstance(step, dict)}
        assert "navigate" in actions, (
            f"expected the real loop to take a navigate step, got trace={trace!r}"
        )
        session_id = mounted["session_id"]
        assert sdk.kernel.sessions[session_id].get("_probe_sniffer_attached") is True
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_run_probe_loop_bounded_degrades_when_probe_hangs():
    """A probe action that never returns must NOT hang mount(): the bounded
    wrapper enforces ``budget.seconds`` off the event-loop thread and degrades
    to a browser-free decision. This is the VM auto-probe hang that blocked T4
    (mount had already compiled all tools before the probe stalled)."""
    sdk = HydraSDK()
    object.__setattr__(sdk.config, "probe_default_budget_seconds", 0.3)

    # A releasable stop-event stands in for a stalled page.goto: the wrapper's
    # deadline must fire while this is still blocking. We release it in the
    # finally so the orphaned worker thread exits and never blocks process exit.
    release = threading.Event()

    def _hang(target, session, budget):
        release.wait(timeout=30)

    sdk._run_probe_loop_for_session = _hang  # type: ignore[assignment]
    session = {"session_id": "s", "capabilities": [], "route_plan": {"route": None}}
    try:
        start = time.monotonic()
        result = await asyncio.wait_for(
            sdk._run_probe_loop_bounded(
                "https://x.example", session, sdk._probe_budget()
            ),
            timeout=5,
        )
        assert time.monotonic() - start < 3, "bounded probe ignored its deadline"
        assert result.should_continue_browser is False
        assert result.stop_reason == "time_budget_exhausted"
    finally:
        release.set()
        await sdk.stop()


@pytest.mark.asyncio
async def test_run_probe_loop_bounded_degrades_when_probe_raises():
    """A probe that raises degrades to the same browser-free decision and never
    propagates out of mount()."""
    sdk = HydraSDK()

    def _boom(target, session, budget):
        raise RuntimeError("boom")

    sdk._run_probe_loop_for_session = _boom  # type: ignore[assignment]
    session = {"session_id": "s", "capabilities": [], "route_plan": {"route": None}}
    try:
        result = await sdk._run_probe_loop_bounded(
            "https://x.example", session, sdk._probe_budget()
        )
        assert result.should_continue_browser is False
        assert result.stop_reason == "probe_error"
    finally:
        await sdk.stop()


@pytest.mark.asyncio
async def test_probe_promotes_and_call_tool_executes_with_no_further_ui_action():
    """The full Task 8 acceptance gate, driven through the real ``HydraSDK``
    product surfaces: ``probe()`` observes an unknown SPA's XHR traffic,
    promotes it to a verified direct capability, and a subsequent
    ``call_tool()`` executes it with the browser already suspended -- proving
    ``execute``/``run``/``call_tool`` can all benefit from a probe-compiled
    capability with no further UI action."""

    from benchmarks.refapp.server import PRODUCTS, ReferenceApp

    app = ReferenceApp()
    base_url = app.start(port=_free_port())
    sdk = HydraSDK()
    # Loopback-only test fixture: grant it explicitly rather than loosening
    # the default egress policy. ``sdk.executor`` (built during __init__,
    # before this attribute existed) is the one ``_run_probe_loop_for_session``
    # actually uses, so it must be updated directly.
    sdk.egress_policy = EgressPolicy(grant=EgressGrant.from_values(hosts=["127.0.0.1"]))
    sdk.executor.egress_policy = sdk.egress_policy
    sdk._scout = mock.AsyncMock(return_value=({"api_found": False}, None))

    try:
        async def fake_launch(session_id, target, goal, mode, *args, **kwargs):
            session = await sdk.kernel.create_session(session_id, target, goal, mode)
            context = kwargs.get("context")
            if context is not None:
                context.mark_browser_launched(True)
            page = FakePage(url=f"{base_url}/app")
            session["enclave"] = _FakeEnclave(page)
            session["page"] = page
            session["_probe_navigate"] = lambda: page.fire_get_json(
                f"{base_url}/api/products", PRODUCTS
            )
            session["execution_context"] = context
            return session, page

        async def fake_compile(session_id, domain, api_results):
            session = sdk.kernel.sessions[session_id]
            session["jit_tools"] = []
            session["capabilities"] = []
            session["route_plan"] = {"route": None}
            session["head_capabilities"] = []

        with mock.patch.object(sdk, "_launch", mock.AsyncMock(side_effect=fake_launch)), \
             mock.patch.object(sdk, "_compile", mock.AsyncMock(side_effect=fake_compile)):
            probed = await sdk.probe(base_url, goal="list products")

        session_id = probed["session_id"]
        session = sdk.kernel.sessions[session_id]

        promoted = [
            cap
            for cap in probed.get("direct_capabilities", [])
            if cap.get("source_type") == "observed_xhr"
        ]
        assert promoted, "expected the observed XHR to be promoted to a direct capability"
        assert promoted[0]["meta"]["verifier_status"] == "verified"

        # The registry fold-in (Task 8 Wave 3) must have made the promoted
        # capability resolvable under its own tool_name.
        registered = [
            cap
            for cap in session.get("capabilities", [])
            if cap.get("source_type") == "observed_xhr"
        ]
        assert registered, "expected the promoted capability in the synced session capabilities"
        tool_name = registered[0]["tool_name"]
        registry = session.get("capability_registry")
        assert registry is not None and registry.get(tool_name) is not None

        # The browser was suspended once a verified direct route existed.
        assert session["enclave"].page is None

        result = await sdk.call_tool(session_id, tool_name, {})

        assert result["success"] is True
        assert result["output"]["status_code"] == 200
        assert result["output"]["success"] is True
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()
        app.stop()


@pytest.mark.asyncio
async def test_north_star_flow_warm_replays_stable_tool_id_after_sdk_restart(
    tmp_path, monkeypatch
):
    """Prove the complete cold-to-warm browser-as-probe product flow."""

    from benchmarks.refapp.server import PRODUCTS, ReferenceApp

    monkeypatch.delenv("HYDRA_ARCHIVE_DB", raising=False)
    app = ReferenceApp()
    base_url = app.start(port=_free_port())
    archive_path = tmp_path / "northstar.db"
    cold_sdk = HydraSDK(config=HydraConfig(archive_db_path=archive_path))
    warm_sdk = None

    def grant_loopback(sdk):
        sdk.egress_policy = EgressPolicy(
            grant=EgressGrant.from_values(hosts=["127.0.0.1"])
        )
        sdk.executor.egress_policy = sdk.egress_policy

    grant_loopback(cold_sdk)
    # Keep the real _scout wrapper so the later SDK instance must cross the
    # persisted H8 profile boundary. Only protocol discovery is stubbed.
    cold_sdk.scout.scout = mock.AsyncMock(return_value={"api_found": False})

    async def fake_launch(session_id, target, goal, mode, *args, **kwargs):
        session = await cold_sdk.kernel.create_session(
            session_id, target, goal, mode
        )
        context = kwargs.get("context")
        if context is not None:
            context.mark_browser_launched(True)
        page = FakePage(url=f"{base_url}/app")
        session["enclave"] = _FakeEnclave(page)
        session["page"] = page
        session["_probe_navigate"] = lambda: page.fire_get_json(
            f"{base_url}/api/products", PRODUCTS
        )
        session["execution_context"] = context
        return session, page

    async def fake_compile(session_id, domain, api_results):
        session = cold_sdk.kernel.sessions[session_id]
        session["jit_tools"] = []
        session["capabilities"] = []
        session["route_plan"] = {"route": None}
        session["head_capabilities"] = []

    try:
        with mock.patch.object(
            cold_sdk, "_launch", mock.AsyncMock(side_effect=fake_launch)
        ) as cold_launch, mock.patch.object(
            cold_sdk, "_compile", mock.AsyncMock(side_effect=fake_compile)
        ):
            cold = await cold_sdk.mount(
                base_url, goal="list products", probe="auto"
            )
            cold_session = cold_sdk.kernel.sessions[cold["session_id"]]
            descriptors = [
                descriptor
                for descriptor in cold_session[
                    "capability_registry"
                ].list_descriptors()
                if descriptor.source.value == "observed_xhr"
            ]

            assert len(descriptors) == 1
            cold_descriptor = descriptors[0]
            stable_tool_id = cold_descriptor.capability_id
            assert cold_descriptor.input_schema["type"] == "object"
            assert cold_descriptor.output_schema is not None
            assert cold_descriptor.output_schema["type"] == "array"
            assert cold["browser_launched"] is True
            assert cold_session["enclave"].page is None
            assert cold_session.get("_probe_browser_suspended") is True
            assert {
                step.get("action")
                for step in cold["probe_result"]["trace"]
            } >= {"navigate", "observe"}

            direct = await cold_sdk.call_tool(
                cold["session_id"], stable_tool_id, {}
            )

            assert direct["status"] == "completed"
            assert direct["capability_id"] == stable_tool_id
            assert direct["output"]["status_code"] == 200
            cold_launch.assert_awaited_once()

        await cold_sdk.orchestrator.close(cold["session_id"])
        await cold_sdk.stop()

        warm_sdk = HydraSDK(config=HydraConfig(archive_db_path=archive_path))
        grant_loopback(warm_sdk)
        warm_sdk.scout.scout = mock.AsyncMock(
            side_effect=AssertionError("warm mount must not repeat protocol discovery")
        )
        with mock.patch.object(
            warm_sdk,
            "_launch",
            mock.AsyncMock(side_effect=AssertionError("warm mount must not launch UI")),
        ) as warm_launch:
            warm = await warm_sdk.mount(
                base_url, goal="list products", probe="auto"
            )
            warm_session = warm_sdk.kernel.sessions[warm["session_id"]]
            warm_entry = warm_session["capability_registry"].get(stable_tool_id)

            assert warm["browser_launched"] is False
            assert warm_entry is not None
            assert warm_entry.descriptor.capability_id == stable_tool_id
            assert warm_entry.descriptor.output_schema == cold_descriptor.output_schema

            replay = await warm_sdk.call_tool(
                warm["session_id"], stable_tool_id, {}
            )

            assert replay["status"] == "completed"
            assert replay["capability_id"] == stable_tool_id
            assert replay["requested_tool"] == stable_tool_id
            assert replay["output"]["status_code"] == 200
            warm_launch.assert_not_awaited()
            warm_sdk.scout.scout.assert_not_awaited()
    finally:
        for sdk in (warm_sdk, cold_sdk):
            if sdk is None:
                continue
            for session_id in tuple(sdk.kernel.sessions):
                await sdk.kernel.delete_session(session_id)
            await sdk.stop()
        app.stop()
