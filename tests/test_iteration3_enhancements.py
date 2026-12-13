import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from hydra_aci.sdk import HydraSDK
from hydra_aci.action_executor import ActionExecutor
from hydra_aci.side_effects import capability_fingerprint


def _grant_runtime_approval(executor, session_id, meta, arguments):
    executor.approvals.grant(
        session_id,
        capability_fingerprint(meta),
        arguments,
        ttl_seconds=30,
    )

@pytest.mark.asyncio
async def test_sdk_dom_rag_query():
    sdk = HydraSDK()
    
    # Mock kernel and compiler
    mock_session = {"enclave": AsyncMock()}
    sdk.kernel.create_session = AsyncMock(return_value=mock_session)
    sdk.compiler.compile_tree = AsyncMock(return_value={"simplified": {}, "fingerprint": "abc"})
    
    # Large markdown that will be chunked
    large_md = "Row 1\n" * 1000 + "\nTarget Information: Price is $99.99\n" + "Row 2\n" * 1000
    sdk.compiler.to_markdown = MagicMock(return_value=large_md)
    sdk._execute_browser_navigation = AsyncMock(return_value={"success": True})
    
    # Mock archive's vector store and rag_query
    # We'll just patch rag_query to simulate it finding the target chunk
    with patch.object(sdk.archive, 'rag_query', return_value=["Target Information: Price is $99.99"]) as mock_rag:
        chunks = await sdk.dom_rag_query("https://test.com", "price")
        
        assert len(chunks) == 1
        assert "Price is $99.99" in chunks[0]
        mock_rag.assert_called_once()
        sdk._execute_browser_navigation.assert_awaited_once()

@pytest.mark.asyncio
async def test_sdk_annotate_and_screenshot(tmp_path):
    sdk = HydraSDK()
    
    # Mock kernel
    mock_page = AsyncMock()
    mock_page.evaluate.return_value = {"1": "Login Button", "2": "Search Bar"}
    mock_session = {"enclave": AsyncMock(start=AsyncMock(return_value=mock_page))}
    sdk.kernel.create_session = AsyncMock(return_value=mock_session)
    sdk._execute_browser_navigation = AsyncMock(return_value={"success": True})
    
    img_path = str(tmp_path / "test.png")
    
    mapping = await sdk.annotate_and_screenshot("https://test.com", img_path)
    
    assert mapping["1"] == "Login Button"
    assert mapping["2"] == "Search Bar"
    mock_page.evaluate.assert_called_once()
    mock_page.screenshot.assert_called_once_with(path=img_path)
    sdk._execute_browser_navigation.assert_awaited_once()

@pytest.mark.asyncio
async def test_action_executor_id_click():
    sdk = HydraSDK()
    mock_page = AsyncMock()
    # Mock evaluate to return a center point
    mock_page.evaluate.return_value = {"x": 150, "y": 300}
    camouflage = MagicMock()
    camouflage.human_mouse_click_at = AsyncMock()
    session_id = "sess123"
    tool_meta = {"action": "id_click"}
    arguments = {"id": "42"}
    sdk.kernel.sessions[session_id] = {"camouflage": camouflage}
    executor = ActionExecutor(sdk)
    _grant_runtime_approval(executor, session_id, tool_meta, arguments)

    result = await executor.execute(mock_page, tool_meta, arguments, session_id)
    
    assert result["success"] is True
    assert "42" in result["details"]
    camouflage.human_mouse_click_at.assert_awaited_once_with(mock_page, 150, 300)
    mock_page.mouse.click.assert_not_called()

@pytest.mark.asyncio
async def test_action_executor_id_click_not_found():
    sdk = HydraSDK()
    mock_page = AsyncMock()
    # Mock evaluate to return None (element not found)
    mock_page.evaluate.return_value = None
    camouflage = MagicMock()
    camouflage.human_mouse_click_at = AsyncMock()
    session_id = "sess123"
    tool_meta = {"action": "id_click"}
    arguments = {"id": "99"}
    sdk.kernel.sessions[session_id] = {"camouflage": camouflage}
    executor = ActionExecutor(sdk)
    _grant_runtime_approval(executor, session_id, tool_meta, arguments)

    result = await executor.execute(mock_page, tool_meta, arguments, session_id)
    
    assert result["success"] is False
    assert "not found" in result["error"].lower()
    camouflage.human_mouse_click_at.assert_not_called()
    mock_page.mouse.click.assert_not_called()
