"""Task 11: MCP elicitation support (server asks the client for structured
input mid-call).

Wave 0 declared the seam: ``RealtimeMCPEngine._elicitation_request(...)``
shapes the outbound ``elicitation/create`` JSON-RPC request. Wave 2 lands the
real round trip: ``RealtimeMCPEngine._elicit(...)`` registers a pending
future, delivers the request into the active ``tools/call`` message stream
when one is in flight (``_elicit_push``), and resolves once a matching
JSON-RPC response arrives via ``process_request``/``process_request_stream``
(``_resolve_pending_elicitation``). ``timeout=None`` (the default) waits for
a genuine answer; a bounded ``timeout`` declines once it elapses instead of
hanging forever for a caller that can never answer.
"""

import pytest

from hydra_aci.mcp_engine import RealtimeMCPEngine


def test_elicitation_request_shapes_a_valid_jsonrpc_request():
    """Wave-0 contract: the message-shaping helper itself is real."""
    request = RealtimeMCPEngine._elicitation_request(
        "elicit-1",
        "What is your shipping ZIP code?",
        {"type": "object", "properties": {"zip": {"type": "string"}}},
    )
    assert request["jsonrpc"] == "2.0"
    assert request["id"] == "elicit-1"
    assert request["method"] == "elicitation/create"
    assert request["params"]["message"] == "What is your shipping ZIP code?"
    assert request["params"]["requestedSchema"]["properties"]["zip"]["type"] == "string"


@pytest.mark.asyncio
async def test_elicit_declines_once_a_bounded_timeout_elapses_without_a_client():
    """Wave 2: a bounded ``timeout`` never hangs when nothing can answer --
    it declines once the timeout elapses. (Wave 0's stub declined
    unconditionally; now that ``_elicit`` genuinely awaits a client
    response, an explicit bound is how a caller opts into "never hang".)"""
    engine = RealtimeMCPEngine()
    response = await engine._elicit(
        "Confirm this purchase?",
        {"type": "object", "properties": {"confirm": {"type": "boolean"}}},
        timeout=0,
    )
    assert response["action"] == "decline"


@pytest.mark.asyncio
async def test_tools_call_can_emit_an_elicitation_request_mid_call():
    """A tool call that needs missing structured input from the caller must
    be able to emit an ``elicitation/create`` request as one of the ordered
    messages yielded by ``process_request_stream``, before the final
    ``tools/call`` response."""
    engine = RealtimeMCPEngine()

    messages = [
        message
        async for message in engine.process_request_stream(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "hydra_auth_connect",
                    "arguments": {"domain": "example.com"},
                },
            }
        )
    ]

    elicit_requests = [m for m in messages if m.get("method") == "elicitation/create"]
    assert elicit_requests
    assert "requestedSchema" in elicit_requests[0]["params"]


@pytest.mark.asyncio
async def test_engine_resolves_elicitation_response_by_matching_request_id():
    """When the client answers an outstanding elicitation request (a
    JSON-RPC response whose id matches the elicit request id), the engine
    must resolve the pending in-flight ``_elicit`` await with that answer
    rather than treating it as an unknown method."""
    engine = RealtimeMCPEngine()

    import asyncio

    elicit_task = asyncio.create_task(
        engine._elicit("Pick one", {"type": "object", "properties": {}})
    )
    await asyncio.sleep(0)  # let the elicit request get emitted/registered

    pending_ids = list(getattr(engine, "_pending_elicitations", {}).keys())
    assert pending_ids, "engine must track the outstanding elicitation request id"

    await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": pending_ids[0],
            "result": {"action": "accept", "content": {"choice": "yes"}},
        }
    )

    result = await elicit_task
    assert result["action"] == "accept"
    assert result["content"]["choice"] == "yes"
