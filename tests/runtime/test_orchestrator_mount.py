import importlib
from unittest.mock import AsyncMock, Mock, patch

import pytest

from hydra_aci.runtime.fsm import LifecycleEvent, LifecycleState
from hydra_aci.runtime.run_contract import RunRequest
from hydra_aci.sdk import HydraSDK


def _structured_discovery() -> dict:
    tool = {
        "name": "list_products",
        "description": "List products from the public catalog",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://shop.example/api/products",
            "source_type": "openapi",
        },
    }
    return {"api_found": True, "fallback_tools": [tool]}


@pytest.mark.asyncio
async def test_run_file_transfers_install_on_the_mounted_browser_page(tmp_path):
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    page = Mock()
    page.on = Mock()
    attachment = tmp_path / "input.pdf"
    attachment.write_bytes(b"%PDF-1.7\n")
    sdk.kernel.sessions["upload-session"] = {"enclave": Mock(page=page)}
    request = RunRequest(
        goal="compress the PDF",
        target="https://example.test/compress",
        attachments=(str(attachment),),
        download_dir=str(tmp_path / "downloads"),
    )

    try:
        await orchestrator._configure_file_transfers("upload-session", request)
        manager = sdk.kernel.sessions["upload-session"]["file_transfer"]
        assert manager.authorize_upload(str(attachment)) == attachment.resolve()
        page.on.assert_called_once()
        assert page.on.call_args.args[0] == "download"
    finally:
        await sdk.close_session("upload-session")
        await sdk.stop()


@pytest.mark.asyncio
async def test_mount_retains_a_ready_workspace_until_explicit_close():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    discovery = _structured_discovery()
    sdk._scout = AsyncMock(return_value=(discovery, None))
    sdk._launch = AsyncMock(side_effect=AssertionError("structured mount needs no browser"))
    sdk.executor.execute = AsyncMock(side_effect=AssertionError("mount must not execute"))

    try:
        result = await orchestrator.mount(
            "https://shop.example",
            goal="list products",
            probe="off",
        )

        session_id = result["session_id"]
        assert result["status"] == "mounted"
        assert result["browser_launched"] is False
        assert session_id in sdk.kernel.sessions
        runtime = sdk.kernel.sessions[session_id]["runtime"]
        assert runtime.snapshot().state is LifecycleState.READY
        assert runtime.snapshot().workspace_id
        sdk._launch.assert_not_awaited()

        closed = await orchestrator.close(session_id)

        assert closed["status"] == "closed"
        assert session_id not in sdk.kernel.sessions
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_mount_uses_browser_fallback_when_structured_tools_do_not_match_goal():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    discovery = _structured_discovery()
    sdk._scout = AsyncMock(return_value=(discovery, None))
    sdk._mount_legacy = AsyncMock(
        return_value={
            "session_id": "browser-session",
            "target": "https://shop.example",
            "status": "mounted",
            "browser_launched": True,
            "capabilities": [],
            "route_plan": {},
        }
    )

    try:
        result = await orchestrator.mount(
            "https://shop.example",
            goal="submit the contact form",
            probe="off",
        )
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()

    assert result["session_id"] == "browser-session"
    assert result["browser_launched"] is True
    sdk._mount_legacy.assert_awaited_once()


@pytest.mark.asyncio
async def test_refresh_recompiles_structured_catalog_in_place_without_browser():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    discovery = _structured_discovery()
    sdk._scout = AsyncMock(return_value=(discovery, None))
    sdk.scout.scout = AsyncMock(return_value=discovery)
    sdk._launch = AsyncMock(side_effect=AssertionError("refresh needs no browser"))

    try:
        mounted = await orchestrator.mount(
            "https://shop.example",
            goal="list products",
            probe="off",
        )
        refreshed = await orchestrator.refresh(mounted["session_id"])

        assert refreshed["session_id"] == mounted["session_id"]
        assert refreshed["status"] == "refreshed"
        assert refreshed["browser_launched"] is False
        assert refreshed["catalog_id"] == mounted["catalog_id"]
        runtime = sdk.kernel.sessions[mounted["session_id"]]["runtime"]
        assert runtime.snapshot().state is LifecycleState.READY
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_refresh_recompiles_current_browser_page_catalog():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    discovery = _structured_discovery()
    sdk._scout = AsyncMock(return_value=(discovery, None))

    dynamic_tool = {
        "name": "select_age",
        "description": "Select the applicant age",
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
        "meta": {
            "action": "select_option",
            "selector": "#age",
            "source_type": "axtree",
        },
    }

    try:
        mounted = await orchestrator.mount(
            "https://shop.example",
            goal="list products",
            probe="off",
        )
        session_id = mounted["session_id"]
        session = sdk.kernel.sessions[session_id]
        session["goal"] = "select applicant age"
        session["enclave"].page = AsyncMock()

        async def fake_refresh_schemas(sid, *, settle=False):
            assert sid == session_id
            assert settle is True
            session["_registry_seed_tools"] = [dynamic_tool]
            sdk._sync_session_capabilities(session_id)

        sdk.refresh_schemas = AsyncMock(side_effect=fake_refresh_schemas)
        sdk.scout.scout = AsyncMock(
            side_effect=AssertionError("browser refresh must compile the live page")
        )
        sdk._merge_sniffer_tools = Mock(return_value=False)

        refreshed = await orchestrator.refresh(session_id)

        sdk.refresh_schemas.assert_awaited_once_with(session_id, settle=True)
        sdk.scout.scout.assert_not_awaited()
        assert refreshed["status"] == "refreshed"
        assert refreshed["browser_launched"] is True
        assert any(tool["name"] == "select_age" for tool in refreshed["tools"])
        assert session["runtime"].snapshot().state is LifecycleState.READY
    finally:
        for open_session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(open_session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_navigate_lazily_acquires_browser_for_structured_workspace():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    enclave = AsyncMock()
    enclave.page = None
    page = AsyncMock()

    async def start_browser(**_kwargs):
        enclave.page = page
        return page

    enclave.start.side_effect = start_browser
    sdk._navigate_legacy = AsyncMock(
        return_value={
            "session_id": "navigate-session",
            "url": "https://shop.example/account",
            "status": "navigated",
            "browser_launched": True,
        }
    )

    try:
        with patch("hydra_aci.kernel.BrowserEnclave", return_value=enclave):
            await sdk.kernel.create_session(
                "navigate-session",
                "https://shop.example",
                "open account",
            )
        result = await orchestrator.navigate(
            "navigate-session",
            "https://shop.example/account",
        )
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()

    assert result["session_id"] == "navigate-session"
    assert result["browser_launched"] is True
    enclave.start.assert_awaited_once()
    sdk._navigate_legacy.assert_awaited_once_with(
        "navigate-session",
        "https://shop.example/account",
    )


@pytest.mark.asyncio
async def test_navigation_failure_restores_ready_session_state():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    discovery = _structured_discovery()
    sdk._scout = AsyncMock(return_value=(discovery, None))
    mounted = await orchestrator.mount(
        "https://shop.example",
        goal="list products",
        probe="off",
    )
    session = sdk.kernel.sessions[mounted["session_id"]]
    session["enclave"].page = AsyncMock()

    async def fail_after_refresh(session_id, _url):
        await sdk.kernel.apply_event(session_id, LifecycleEvent.REFRESH)
        raise RuntimeError("navigation failed")

    sdk._navigate_legacy = AsyncMock(side_effect=fail_after_refresh)
    try:
        with pytest.raises(RuntimeError, match="navigation failed"):
            await orchestrator.navigate(
                mounted["session_id"],
                "https://shop.example/account",
            )
        assert session["runtime"].snapshot().state is LifecycleState.READY
    finally:
        await orchestrator.close(mounted["session_id"])
        await sdk.stop()


@pytest.mark.asyncio
async def test_navigation_updates_target_and_retains_lazy_browserbase_project():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    discovery = _structured_discovery()
    sdk._scout = AsyncMock(return_value=(discovery, None))
    mounted = await orchestrator.mount(
        "https://shop.example",
        goal="list products",
        probe="off",
        browserbase_project_id="project-123",
    )
    session = sdk.kernel.sessions[mounted["session_id"]]
    page = AsyncMock()

    async def start_browser(**_kwargs):
        session["enclave"].page = page
        return page

    session["enclave"].start = AsyncMock(side_effect=start_browser)
    sdk._navigate_legacy = AsyncMock(
        return_value={
            "session_id": mounted["session_id"],
            "url": "https://shop.example/account",
            "status": "navigated",
        }
    )
    try:
        await orchestrator.navigate(
            mounted["session_id"],
            "https://shop.example/account",
        )
        session["enclave"].start.assert_awaited_once_with(
            browserbase_project_id="project-123"
        )
        assert session["target"] == "https://shop.example/account"
    finally:
        await orchestrator.close(mounted["session_id"])
        await sdk.stop()
