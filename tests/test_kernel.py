import pytest
from hydra_aci.kernel import OrchestrationKernel, SessionState

@pytest.mark.asyncio
async def test_session_lifecycle():
    kernel = OrchestrationKernel()
    
    # Initialize a mock session
    session_id = "test-session"
    session_info = await kernel.create_session(
        session_id=session_id,
        target="example.com",
        goal="Extract data"
    )
    
    assert session_info["session_id"] == session_id
    assert session_info["target"] == "example.com"
    assert session_info["state"] == SessionState.INIT
    
    # Test state transitions
    await kernel.transition_state(session_id, SessionState.DISCOVERING)
    assert kernel.sessions[session_id]["state"] == SessionState.DISCOVERING
    
    # Close session
    # We mock closing because start was never called in this unit test
    await kernel.transition_state(session_id, SessionState.TEARDOWN)
    assert kernel.sessions[session_id]["state"] == SessionState.TEARDOWN
