import pytest
from unittest.mock import AsyncMock, MagicMock
from hydra_aci.sdk import HydraSDK


@pytest.fixture(autouse=True)
def _disable_fetch_ladder_network(monkeypatch):
    """Task 13: see the identically-named fixture in tests/test_data_api.py
    -- this file's scrape() test mocks ``_with_page`` directly around
    "https://example.com" and predates scrape()'s structured-first
    fetch-ladder fast path, which would otherwise issue a real (slow) HTTP
    GET to that live, public domain and bypass the mocked browser path this
    test actually exercises.
    """
    from hydra_aci.data.fetch_ladder import FetchLadder

    async def _no_network(self, url, sdk):
        return None

    monkeypatch.setattr(FetchLadder, "_fetch_raw_uncached", _no_network)


@pytest.mark.asyncio
async def test_sdk_scrape_drift_detected():
    """Test that scrape() correctly populates drift_detected."""
    sdk = HydraSDK()

    # Mock the archive
    sdk.archive = MagicMock()
    sdk.archive.check_drift.return_value = True
    
    # Mock compiler
    sdk.compiler = MagicMock()
    sdk.compiler.compile_tree = AsyncMock(return_value={
        "simplified": {"type": "root"},
        "fingerprint": "mock_hash_123"
    })
    
    # Mock executor
    sdk.executor = MagicMock()
    sdk.executor._extract_links = AsyncMock(return_value=["http://example.com/link"])
    
    # Mock _with_page
    class MockWithPage:
        async def __aenter__(self):
            return MagicMock(), "session_123"
        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass
            
    sdk._with_page = MagicMock(return_value=MockWithPage())
    
    result = await sdk.scrape("https://example.com", formats=("markdown", "links"))
    
    assert result["drift_detected"] is True
    assert result["links"] == ["http://example.com/link"]
    sdk.archive.check_drift.assert_called_with("example.com", "mock_hash_123")

@pytest.mark.asyncio
async def test_sdk_replay_successful_read_only_trace():
    """Test that replay() executes verified read-only actions by trace ID."""
    sdk = HydraSDK()
    
    sdk.archive = MagicMock()
    sdk.archive.get_trace_by_id.return_value = {
        "id": 42,
        "domain": "example.com",
        "goal": "Test goal",
        "replay_safe": True,
        "action_sequence": [
            {"tool": "extract_content", "args": {"selector": "main"}},
            {"tool": "screenshot", "args": {"path": "capture.png"}}
        ]
    }
    
    # Mock the Kernel to inject the registry seed tools
    sdk.kernel = MagicMock()
    sdk.kernel.sessions = {
        "session_123": {
            "_registry_seed_tools": [
                {"name": "extract_content", "meta": {"action": "extract_content"}},
                {"name": "screenshot", "meta": {"action": "screenshot"}}
            ]
        }
    }
    
    # Mock _with_page
    class MockWithPage:
        async def __aenter__(self):
            return MagicMock(), "session_123"
        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass
            
    sdk._with_page = MagicMock(return_value=MockWithPage())
    
    sdk.executor = MagicMock()
    sdk.executor.execute = AsyncMock(side_effect=[
        {"success": True, "content": "Example"},
        {"success": True, "path": "capture.png"}
    ])
    
    result = await sdk.replay("42")
    
    assert result["success"] is True
    assert result["trace_id"] == "42"
    assert len(result["steps"]) == 2
    assert sdk.executor.execute.call_count == 2
    
    # Verify execute arguments
    call1 = sdk.executor.execute.call_args_list[0]
    assert call1.args[1]["action"] == "extract_content"
    assert call1.args[1]["capability_id"].startswith("cap_")
    assert call1.args[1]["semantic_fingerprint"].startswith("sha256:")
    assert call1.args[2] == {"selector": "main"}
    
    call2 = sdk.executor.execute.call_args_list[1]
    assert call2.args[1]["action"] == "screenshot"
    assert call2.args[1]["capability_id"].startswith("cap_")
    assert call2.args[1]["semantic_fingerprint"].startswith("sha256:")
    assert call2.args[2] == {"path": "capture.png"}

@pytest.mark.asyncio
async def test_sdk_replay_not_replay_safe():
    """Test that replay() raises error if trace is not replay_safe."""
    sdk = HydraSDK()
    
    sdk.archive = MagicMock()
    sdk.archive.get_trace_by_id.return_value = {
        "id": 43,
        "domain": "example.com",
        "replay_safe": False,
        "action_sequence": []
    }
    
    with pytest.raises(ValueError, match="not marked replay_safe"):
        await sdk.replay("43")
