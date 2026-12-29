"""STDIO MCP server for Project Hydra.

Architecture
------------
* **Transport**: pure STDIO (stdin/stdout JSON-RPC 2.0).  This module is a
  transport wrapper over :class:`hydra_aci.mcp_engine.RealtimeMCPEngine`; MCP
  lifecycle, tool catalog revisioning, and destination-independent tool
  synthesis live in the engine.
* **Session model**: each OS process runs exactly **one browser session**; the
  session is created lazily on the first ``navigate`` call and closed through
  ``HydraSDK.close_session`` when stdin reaches EOF, preserving Kernel teardown
  metadata for MCP harnesses.
* **MCP protocol version**: advertised from
  :data:`hydra_aci.adapters.mcp.MCP_PROTOCOL_VERSION`, with older supported client
  versions negotiated during ``initialize``.
* **Dynamic tools / ``tools/list_changed``**: the static ``navigate`` and
  ``hydra_execute`` tools are always present.  After a successful ``navigate``
  call — and after every
  subsequent ``tools/call`` that may mutate the DOM — the server emits a
  ``notifications/tools/list_changed`` notification so that MCP clients
  re-fetch the tool list and discover the freshly generated JIT tools for the
  current page.
  The current engine records revision events and emits notifications when the
  visible synthesized catalog changes; destination websites do not need to
  expose MCP for this to work.
* **Resources / ``resources/list_changed``**: the same engine exposes read-only
  JSON resources for Hydra capabilities, static tools, the current session,
  current/per-tool schemas, and catalog revision events. Session resources are
  redaction-safe and avoid raw URL query values, page text, cookies, and
  credentials. ``resources/subscribe`` watches existing resource fingerprints
  and emits ``notifications/resources/updated`` when their redaction-safe
  content changes.
* **Prompts**: ``prompts/list`` and ``prompts/get`` expose static HYDRA
  workflow prompts for one-shot execution, live web-session mounting, and
  current-session inspection. These prompts guide clients toward the existing
  tools/resources; they do not own routing or browser behavior.
* **Cancellation**: ``notifications/cancelled`` is handled by the shared engine
  so long-running requests can be cancelled by request id without embedding
  cancellation logic in each transport.
* **Approval**: a financial or destructive pause is answered by the person on a
  loopback page (:mod:`hydra_aci.person_approval`), never by a tool call. The
  page link goes to their browser, terminal or this process's stderr.
* **Progress**: request-scoped ``params._meta.progressToken`` values are
  surfaced as ``notifications/progress`` by the shared engine and printed as
  soon as they are yielded, before the final response when the tool is still
  running.
* **Logging**: ``logging/setLevel`` enables redaction-safe
  ``notifications/message`` events from the shared engine and streams them
  without leaking raw arguments, targets, page text, cookies, or credentials.
* **HTTP transport**: implemented separately in
  :mod:`hydra_aci.mcp_http_server`, which reuses the same real-time engine over a
  local HTTP endpoint.

Entry point
-----------
Run stdio as ``python -m hydra_aci.mcp_server`` (or ``hydra-mcp``). Run the HTTP
transport as ``python -m hydra_aci.mcp_http_server`` (or ``hydra-mcp-http``).
"""

import asyncio
import json
import sys
import logging
from typing import Optional, Any, Dict

from hydra_aci.mcp_engine import RealtimeMCPEngine
from hydra_aci.person_approval import PersonApprovalGate, deliver_to_browser

# Configure logging to write to stderr so it doesn't corrupt stdout JSONRPC
logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger("hydra_aci.mcp_server")

class StdioMCPServer:
    def __init__(self):
        # The calling client reads this process's output: the approval link is never printed.
        self.engine = RealtimeMCPEngine(approval_gate=PersonApprovalGate(deliver=deliver_to_browser))
        # Compatibility attributes for tests and callers that constructed the
        # old stdio server directly.  The engine owns the real state.
        self.sdk = self.engine.sdk
        self.adapter = self.engine.adapter

    @property
    def default_session_id(self) -> Optional[str]:
        return self.engine.default_session_id

    @default_session_id.setter
    def default_session_id(self, value: Optional[str]) -> None:
        self.engine.default_session_id = value

    def _static_tools(self) -> list[Dict[str, Any]]:
        """Return tools available before a browser session exists."""
        return self.engine.static_tools()

    async def _handle_navigate(self, target: str) -> str:
        """Navigates to a URL and initializes the JIT tools for this MCP connection."""
        message = await self.engine.handle_navigate(target)
        self.engine.sync_tool_catalog(reason="navigate")
        return message

    async def process_message(self, line: str):
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            for message in await self.engine.process_line(line):
                print(message, flush=True)
            return

        async for message in self.engine.process_request_stream(request):
            print(json.dumps(message, default=str), flush=True)

    async def send_response(self, req_id: Any, result: Any):
        if req_id is None:
            return
        msg = {"jsonrpc": "2.0", "id": req_id, "result": result}
        print(json.dumps(msg), flush=True)

    async def send_error(self, req_id: Any, code: int, message: str):
        if req_id is None:
            return
        msg = {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
        print(json.dumps(msg), flush=True)
        
    async def send_notification(self, method: str, params: Optional[Dict[str, Any]] = None):
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params:
            msg["params"] = params
        print(json.dumps(msg), flush=True)

    async def run(self):
        logger.info("Starting Hydra MCP Server on stdio")
        try:
            async for line in self._stdin_lines():
                await self.process_message(line)  # Sequential processing ensures message ordering
        except Exception as e:
            logger.error(f"Error reading stdio: {e}")

        if self.default_session_id:
            try:
                await self.engine.shutdown()
            except Exception as exc:
                logger.warning(
                    "Failed to close SDK session %s during MCP teardown: %s",
                    self.default_session_id,
                    exc,
                )

    async def _stdin_lines(self):
        if sys.platform == "win32":
            while True:
                line = await asyncio.to_thread(sys.stdin.readline)
                if not line:
                    break
                yield str(line).strip()
            return

        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        try:
            await loop.connect_read_pipe(lambda: protocol, sys.stdin)
        except NotImplementedError:
            while True:
                line = await asyncio.to_thread(sys.stdin.readline)
                if not line:
                    break
                yield str(line).strip()
            return

        while True:
            line = await reader.readline()
            if not line:
                break # EOF
            yield line.decode("utf-8").strip()

def main() -> None:
    """Sync entry point for the ``hydra-mcp`` console script.

    The run loop first tries asyncio pipe readers and falls back to a threaded
    ``sys.stdin.readline`` path when a platform does not support pipe
    transports. On Windows we intentionally keep the default Proactor policy so
    Playwright/browser subprocess launch remains available; stdio uses the
    fallback path there.
    """
    # Setup-time authorization for advanced capabilities. The MCP server is
    # NON-INTERACTIVE at runtime (the agent calls tools programmatically, no
    # TTY), so authorization is granted here at CONFIGURATION time, never
    # mid-session. Two config-time mechanisms for the mcpServers entry:
    #   1. args: ["-m", "hydra_aci.mcp_server", "--authorize"]  -> persists the
    #      one-time grant on startup (informed: see ACCEPTANCE_TEXT / AUP.md).
    #   2. env:  {"HYDRA_AUTHORIZED_USE": "1"}              -> honored directly
    #      by authorization.is_authorized() on every run.
    if "--authorize" in sys.argv[1:]:
        from .authorization import grant_authorization, ACCEPTANCE_TEXT
        grant_authorization(True, note="mcp-config --authorize")
        logger.info("Hydra MCP: advanced-capability authorization granted at startup.")
        logger.info("Hydra MCP: authorized scope -> %s", ACCEPTANCE_TEXT)
    try:
        from .authorization import is_authorized
        logger.info(
            "Hydra MCP: advanced capabilities %s (set --authorize or "
            "HYDRA_AUTHORIZED_USE=1 in the mcpServers config to enable).",
            "ENABLED" if is_authorized() else "disabled (default)",
        )
    except Exception:
        pass

    server = StdioMCPServer()
    asyncio.run(server.run())


if __name__ == "__main__":
    main()
