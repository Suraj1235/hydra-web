"""Tests for kernel.py hardening changes (Task B1).

Covers:
- SessionState(str, Enum) equality with plain strings.
- JSON-RPC -32700 for bad JSON input.
- JSON-RPC -32601 for unknown / not-implemented method.
- JSON-RPC -32600 for invalid request (missing method key).
- JSON-RPC -32602 for missing required params.
- JSON-RPC -32603 for unexpected internal error.
- session.list happy path (basic smoke test).
- ws_max_size / ws_ping_interval plumbed from config.
- Stale-enclave close exception is logged, not swallowed silently.
"""
import asyncio
import json
import logging
import pytest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from hydra_aci.kernel import (
    FSM_MERMAID_DOC_END,
    FSM_MERMAID_DOC_START,
    OrchestrationKernel,
    SessionState,
    VALID_TRANSITIONS,
    fsm_mermaid,
)
from hydra_aci.config import HydraConfig


# ---------------------------------------------------------------------------
# SessionState enum tests
# ---------------------------------------------------------------------------

class TestSessionStateEnum:
    def test_enum_equals_string(self):
        """SessionState(str, Enum) values compare equal to their string counterparts."""
        assert SessionState.INIT == "init"
        assert SessionState.DISCOVERING == "discovering"
        assert SessionState.INGESTING == "ingesting"
        assert SessionState.EXECUTING == "executing"
        assert SessionState.TEARDOWN == "teardown"

    def test_enum_value_is_string(self):
        assert isinstance(SessionState.INIT, str)

    def test_enum_in_set_of_strings(self):
        """Enum members must be found in plain-string sets (used by VALID_TRANSITIONS)."""
        allowed = {"discovering", "teardown"}
        assert SessionState.DISCOVERING in allowed

    def test_string_in_set_of_enums(self):
        """Plain strings must be found in sets of enum members (reverse direction)."""
        allowed = {SessionState.DISCOVERING, SessionState.TEARDOWN}
        assert "discovering" in allowed

    def test_all_members_present(self):
        names = {m.value for m in SessionState}
        assert names == {"init", "discovering", "ingesting", "executing", "teardown"}


# ---------------------------------------------------------------------------
# Helpers — fake WebSocket
# ---------------------------------------------------------------------------

def test_kernel_fsm_diagram_matches_code():
    diagram = fsm_mermaid()

    assert diagram.startswith("stateDiagram-v2")
    for source, targets in VALID_TRANSITIONS.items():
        if not targets:
            assert f"{source} --> [*]" in diagram
        for target in sorted(targets):
            assert f"{source} --> {target}" in diagram

    docs = Path("docs/architecture.md").read_text(encoding="utf-8")
    start = docs.index(FSM_MERMAID_DOC_START) + len(FSM_MERMAID_DOC_START)
    end = docs.index(FSM_MERMAID_DOC_END)
    embedded = docs[start:end].strip()

    assert embedded == f"```mermaid\n{diagram}\n```"


class FakeWebSocket:
    """Minimal stand-in that feeds one message and captures the response."""

    def __init__(self, message: str):
        self._messages = [message]
        self.sent: list = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._messages:
            return self._messages.pop(0)
        raise StopAsyncIteration

    async def send(self, data: str):
        self.sent.append(json.loads(data))


# ---------------------------------------------------------------------------
# JSON-RPC error code tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bad_json_returns_32700():
    """-32700 Parse error must be returned for messages that are not valid JSON."""
    kernel = OrchestrationKernel()
    ws = FakeWebSocket("not valid json {{{{")
    await kernel.handle_rpc(ws, "/")
    assert len(ws.sent) == 1
    resp = ws.sent[0]
    assert resp["error"]["code"] == -32700
    assert resp["id"] is None


@pytest.mark.asyncio
async def test_missing_method_returns_32600():
    """-32600 Invalid Request must be returned when 'method' key is absent."""
    kernel = OrchestrationKernel()
    ws = FakeWebSocket(json.dumps({"jsonrpc": "2.0", "id": 1, "params": {}}))
    await kernel.handle_rpc(ws, "/")
    assert len(ws.sent) == 1
    resp = ws.sent[0]
    assert resp["error"]["code"] == -32600
    assert resp["id"] == 1


@pytest.mark.asyncio
async def test_unknown_method_returns_32601():
    """-32601 Method not found must be returned for an unrecognised method name."""
    kernel = OrchestrationKernel()
    ws = FakeWebSocket(json.dumps({
        "jsonrpc": "2.0",
        "id": 42,
        "method": "does.not.exist",
        "params": {},
    }))
    await kernel.handle_rpc(ws, "/")
    assert len(ws.sent) == 1
    resp = ws.sent[0]
    assert resp["error"]["code"] == -32601
    assert resp["id"] == 42


@pytest.mark.asyncio
async def test_missing_required_param_returns_32602():
    """-32602 Invalid params must be returned when a required key is absent.

    session.init requires 'target' and 'goal'; omitting them causes KeyError inside
    execute_rpc_method, which handle_rpc maps to -32602.
    """
    kernel = OrchestrationKernel()
    # Missing 'target' and 'goal'
    ws = FakeWebSocket(json.dumps({
        "jsonrpc": "2.0",
        "id": 7,
        "method": "session.init",
        "params": {"session_id": "s1"},
    }))
    await kernel.handle_rpc(ws, "/")
    assert len(ws.sent) == 1
    resp = ws.sent[0]
    assert resp["error"]["code"] == -32602
    assert resp["id"] == 7


@pytest.mark.asyncio
async def test_internal_error_returns_32603():
    """-32603 Internal error must be returned for unexpected exceptions."""
    kernel = OrchestrationKernel()

    async def boom(method, params):
        raise RuntimeError("something exploded unexpectedly")

    ws = FakeWebSocket(json.dumps({
        "jsonrpc": "2.0",
        "id": 99,
        "method": "session.list",
        "params": {},
    }))
    with patch.object(kernel, "execute_rpc_method", side_effect=boom):
        await kernel.handle_rpc(ws, "/")

    assert len(ws.sent) == 1
    resp = ws.sent[0]
    assert resp["error"]["code"] == -32603
    assert resp["id"] == 99


# ---------------------------------------------------------------------------
# Happy path — session.list
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_session_list_returns_result():
    """session.list with no active sessions returns an empty list without error."""
    kernel = OrchestrationKernel()
    ws = FakeWebSocket(json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "session.list",
        "params": {},
    }))
    await kernel.handle_rpc(ws, "/")
    assert len(ws.sent) == 1
    resp = ws.sent[0]
    assert "result" in resp
    assert resp["result"]["sessions"] == []
    assert resp["id"] == 1


@pytest.mark.asyncio
async def test_session_list_reflects_active_sessions():
    """session.list should enumerate all currently-held sessions."""
    kernel = OrchestrationKernel()
    # Inject a fake session directly without starting a browser
    kernel.sessions["abc"] = {
        "session_id": "abc",
        "target": "https://example.com",
        "goal": "test",
        "state": SessionState.DISCOVERING,
        "enclave": MagicMock(),
        "history": [],
        "discovered_apis": [],
        "cached_schemas": None,
        "_created_at": 0,
    }
    ws = FakeWebSocket(json.dumps({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "session.list",
        "params": {},
    }))
    await kernel.handle_rpc(ws, "/")
    resp = ws.sent[0]
    sessions = resp["result"]["sessions"]
    assert len(sessions) == 1
    assert sessions[0]["session_id"] == "abc"
    assert sessions[0]["state"] == "discovering"


@pytest.mark.asyncio
async def test_create_session_attaches_fingerprint_report():
    """Kernel sessions expose the H5 redaction-safe fingerprint report."""
    kernel = OrchestrationKernel()
    enclave = MagicMock()
    enclave.get_fingerprint_report.return_value = {
        "head": "H5",
        "profile_id": "a" * 64,
        "seed_redacted": True,
    }

    with patch("hydra_aci.kernel.BrowserEnclave", return_value=enclave):
        session = await kernel.create_session(
            session_id="fp-session",
            target="https://example.com",
            goal="inspect",
        )

    assert session["fingerprint_report"]["head"] == "H5"
    assert session["fingerprint_report"]["profile_id"] == "a" * 64
    assert session["fingerprint_report"]["seed_redacted"] is True


# ---------------------------------------------------------------------------
# ws_max_size / ws_ping_interval from config
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_start_server_uses_config_ws_tunables():
    """start_server must pass ws_max_size and ws_ping_interval from config to websockets.serve."""
    cfg = HydraConfig()
    cfg.ws_max_size = 1234567
    cfg.ws_ping_interval = 99.0
    kernel = OrchestrationKernel(config=cfg)

    mock_server = MagicMock()
    mock_server.close = MagicMock()
    mock_server.wait_closed = AsyncMock()

    with patch("websockets.serve", new_callable=AsyncMock, return_value=mock_server) as mock_serve:
        # Wrap cleanup so the task doesn't run indefinitely
        async def _fake_cleanup():
            await asyncio.sleep(0)

        with patch.object(kernel, "cleanup_expired_sessions", _fake_cleanup):
            await kernel.start_server()

        _, _call_kwargs = mock_serve.call_args[0], mock_serve.call_args[1]
        assert mock_serve.call_args is not None
        kwargs = mock_serve.call_args.kwargs
        assert kwargs.get("max_size") == 1234567
        assert kwargs.get("ping_interval") == 99.0


# ---------------------------------------------------------------------------
# Stale-session enclave close exception is logged (not silently swallowed)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stale_enclave_close_exception_is_logged(caplog):
    """When closing a stale enclave raises, the exception must be logged at WARNING level."""
    kernel = OrchestrationKernel()

    bad_enclave = AsyncMock()
    bad_enclave.close.side_effect = OSError("connection refused")

    kernel.sessions["dup"] = {
        "session_id": "dup",
        "target": "https://x.com",
        "goal": "g",
        "state": SessionState.INIT,
        "enclave": bad_enclave,
        "history": [],
        "discovered_apis": [],
        "cached_schemas": None,
        "_created_at": 0,
    }

    with caplog.at_level(logging.WARNING, logger="hydra_aci.kernel"):
        # Creating the same session id again should trigger the stale-close path.
        # We stop after the close attempt — no real browser needed.
        with patch("hydra_aci.kernel.BrowserEnclave") as MockEnclave:
            MockEnclave.return_value = AsyncMock()
            await kernel.create_session(
                session_id="dup",
                target="https://x.com",
                goal="g",
            )

    # The warning about the collision must have been logged.
    assert any("id collision" in r.message or "dup" in r.message for r in caplog.records), \
        f"Expected warning about stale session close; got: {[r.message for r in caplog.records]}"
