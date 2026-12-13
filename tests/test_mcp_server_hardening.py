"""Tests for mcp_server.py teardown hardening (Task B10 / P2-3).

Covers:
- On EOF/teardown, sdk.close_session is called with the active session id.
- close_session is called even when the session is not in the sessions dict.
- The stdio server does not close enclaves directly; SDK close owns teardown.
- If close_session raises, a warning is logged and the exception is suppressed.
"""
import asyncio
import io
import logging
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from hydra_aci.mcp_server import StdioMCPServer


def _make_server_with_session(session_id: str = "test-session-abc"):
    """Return an MCP server with a mocked SDK/kernel and active session id."""
    server = StdioMCPServer()
    server.default_session_id = session_id

    mock_kernel = MagicMock()
    mock_kernel.delete_session = AsyncMock(return_value=True)
    mock_kernel.sessions = {}
    server.sdk.kernel = mock_kernel
    server.sdk.close_session = AsyncMock(return_value={
        "session_id": session_id,
        "status": "closed",
        "execution_context": {
            "terminal": True,
            "kernel_state": "teardown",
            "session_open": False,
        },
    })
    return server


async def _run_server_to_eof(server: StdioMCPServer, messages: list[str] | None = None):
    """Simulate the server run loop receiving optional messages, then EOF."""
    payloads = [(m + "\n").encode() for m in (messages or [])]

    reader = asyncio.StreamReader()
    for payload in payloads:
        reader.feed_data(payload)
    reader.feed_eof()

    loop = asyncio.get_running_loop()

    async def fake_connect(factory, pipe):
        protocol = factory()
        return None, protocol

    with patch.object(loop, "connect_read_pipe", side_effect=fake_connect):
        server.process_message = AsyncMock()
        with patch("asyncio.StreamReader", return_value=reader):
            with patch("asyncio.StreamReaderProtocol"):
                with patch("builtins.print"):
                    await server.run()


class TestMCPServerTeardownClosesSession:
    @pytest.mark.asyncio
    async def test_close_session_called_on_eof(self):
        """close_session must be called with the active session id when EOF is hit."""
        session_id = "eof-session-001"
        server = _make_server_with_session(session_id)

        await _run_server_to_eof(server)

        server.sdk.close_session.assert_awaited_once_with(session_id)
        server.sdk.kernel.delete_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_session_called_when_session_not_in_sessions_dict(self):
        """close_session is called even if the session id is not in kernel.sessions."""
        session_id = "no-enclave-session"
        server = _make_server_with_session(session_id)
        server.sdk.kernel.sessions = {}

        await _run_server_to_eof(server)

        server.sdk.close_session.assert_awaited_once_with(session_id)
        server.sdk.kernel.delete_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_server_does_not_close_enclave_directly_when_session_exists(self):
        """SDK close_session owns enclave close and terminal metadata."""
        session_id = "with-enclave-session"
        server = _make_server_with_session(session_id)

        mock_enclave = AsyncMock()
        server.sdk.kernel.sessions = {
            session_id: {"enclave": mock_enclave}
        }

        await _run_server_to_eof(server)

        mock_enclave.close.assert_not_called()
        server.sdk.close_session.assert_awaited_once_with(session_id)
        server.sdk.kernel.delete_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_session_not_called_when_no_active_session(self):
        """If no session was ever created, close_session must not be called."""
        server = StdioMCPServer()
        server.default_session_id = None

        mock_kernel = MagicMock()
        mock_kernel.delete_session = AsyncMock()
        mock_kernel.sessions = {}
        server.sdk.kernel = mock_kernel
        server.sdk.close_session = AsyncMock()

        await _run_server_to_eof(server)

        server.sdk.close_session.assert_not_called()
        mock_kernel.delete_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_session_exception_is_suppressed_with_warning(self, caplog):
        """If close_session raises, the exception must be swallowed and logged."""
        session_id = "failing-session"
        server = _make_server_with_session(session_id)
        server.sdk.close_session = AsyncMock(
            side_effect=RuntimeError("connection closed")
        )

        with caplog.at_level(logging.WARNING, logger="hydra_aci.mcp_server"):
            await _run_server_to_eof(server)

        warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("connection closed" in m or session_id in m for m in warning_messages), (
            f"Expected a warning mentioning the session or error; got: {warning_messages}"
        )

    @pytest.mark.asyncio
    async def test_close_session_called_with_correct_session_id_after_navigate(self):
        """Teardown uses the same session id established by navigate."""
        expected_id = "navigate-then-eof-session"
        server = _make_server_with_session(expected_id)

        mock_enclave = AsyncMock()
        mock_page = AsyncMock()
        server.sdk.kernel.sessions = {
            expected_id: {"enclave": mock_enclave, "page": mock_page}
        }

        await _run_server_to_eof(server)

        server.sdk.close_session.assert_awaited_once_with(expected_id)
        server.sdk.kernel.delete_session.assert_not_called()


@pytest.mark.asyncio
async def test_run_falls_back_when_connect_read_pipe_is_not_supported():
    """Windows stdio pipes may not support connect_read_pipe; stdin still works."""
    server = StdioMCPServer()
    server.process_message = AsyncMock()
    loop = asyncio.get_running_loop()

    with patch.object(loop, "connect_read_pipe", side_effect=NotImplementedError), \
         patch("sys.stdin", io.StringIO('{"jsonrpc":"2.0","id":1,"method":"initialize"}\n')), \
         patch("builtins.print"):
        await server.run()

    server.process_message.assert_awaited_once_with(
        '{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    )


@pytest.mark.asyncio
async def test_run_uses_threaded_stdin_reader_on_windows():
    """Windows keeps Proactor for browser subprocesses and avoids pipe readers."""
    server = StdioMCPServer()
    server.process_message = AsyncMock()
    loop = asyncio.get_running_loop()

    with patch("sys.platform", "win32"), \
         patch.object(loop, "connect_read_pipe", side_effect=AssertionError("pipe reader should not be used on Windows")) as connect_read_pipe, \
         patch("sys.stdin", io.StringIO('{"jsonrpc":"2.0","id":1,"method":"initialize"}\n')), \
         patch("builtins.print"):
        await server.run()

    connect_read_pipe.assert_not_called()
    server.process_message.assert_awaited_once_with(
        '{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    )


def test_main_does_not_force_windows_selector_policy():
    """Windows Proactor is needed for browser subprocesses; stdin has a fallback."""
    from hydra_aci import mcp_server

    fake_server = MagicMock()
    fake_server.run = MagicMock(return_value=object())

    with patch("sys.platform", "win32"), \
         patch.object(mcp_server, "StdioMCPServer", return_value=fake_server), \
         patch("asyncio.run"), \
         patch("asyncio.set_event_loop_policy") as set_policy, \
         patch("hydra_aci.authorization.is_authorized", return_value=False):
        mcp_server.main()

    set_policy.assert_not_called()
