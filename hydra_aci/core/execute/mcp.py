"""Call MCP tools with the official SDK, every HTTP request sent through :class:`Egress`.

Why: discovery may only list (``resolve.mcp_transport``), so calls have their
own transport. It refuses any call but the one asked for, with exactly the
asked arguments; a read is armed on the gate as that one tool, a write as that
one request. Before calling, the tool's pinned declaration is compared with
what the server offers now: a changed tool is not the tool the person admitted.

Importing this module is cheap; the ``mcp`` extra is imported on first call.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from typing import Any

from ..ports import (Egress, EgressError, EgressRefused, ExpectedRequest, FetchRequest, Purpose, RequestGate,
                     ServerStore)
from ..schema import IdentityMode, canonical_json, constants, jsonable, origin_of
from .base import body_leaves
from .types import McpResult

__all__ = ["EgressMcpCaller"]

_HOP_BY_HOP = frozenset({"host", "content-length", "connection", "accept-encoding", "user-agent",
                         "transfer-encoding"})
_MAX_BYTES = 4 * constants.MIB
_MAX_LIST_PAGES = 100


class _State:
    """What the transport saw of one tool call."""

    def __init__(self) -> None:
        self.refused = ""
        self.sent = False  # the tools/call request left
        self.answered = False  # ... and something came back
        self.status = 0


def _root_cause(error: BaseException) -> str:
    """The first real message inside the SDK's task-group wrappers."""

    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return f"{type(error).__name__}: {error}"


def _text(content: Any) -> str:
    parts = [getattr(block, "text", None) for block in content or ()]
    return "\n".join(p for p in parts if isinstance(p, str))


class EgressMcpCaller:
    """:class:`~hydra_aci.core.execute.types.McpCaller` for streamable HTTP servers."""

    def __init__(self, egress: Egress, servers: ServerStore | None, *, gate: RequestGate | None = None) -> None:
        self.egress = egress
        self.servers = servers
        self.gate = gate

    async def call(self, server_id: str, tool: str, arguments: Mapping[str, Any], *, intent_id: str | None,
                   identity: IdentityMode, timeout_s: float) -> McpResult:
        server = await self.servers.get_server(server_id) if self.servers is not None else None
        if server is None or server.revoked:
            return McpResult(refused=True, detail="the server is not admitted" if server is None else
                             "the server was revoked")
        if server.transport != "streamable-http":
            return McpResult(refused=True, detail=f"{server.transport} servers are not run by this executor")
        if tool not in server.tools:
            return McpResult(refused=True, detail=f"{tool} was not admitted")
        return await self._call(server.artifact, tool, arguments, intent_id=intent_id, identity=identity,
                                timeout_s=timeout_s, pin=server.tools[tool])

    async def call_endpoint(self, url: str, tool: str, arguments: Mapping[str, Any], *, intent_id: str | None,
                            identity: IdentityMode, timeout_s: float) -> McpResult:
        return await self._call(url, tool, arguments, intent_id=intent_id, identity=identity, timeout_s=timeout_s,
                                pin=None)

    async def _call(self, url: str, tool: str, arguments: Mapping[str, Any], *, intent_id: str | None,
                    identity: IdentityMode, timeout_s: float, pin: str | None) -> McpResult:
        import anyio
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client
        from mcp.types import Implementation

        from ..._version import __version__
        from ..resolve.mcp_servers import mcp_pins

        sent_arguments: dict[str, Any] = jsonable(dict(arguments))
        state = _State()
        transport = _transport(self.egress, self.gate, url, tool, sent_arguments, intent_id, identity, timeout_s,
                               state)
        try:
            with anyio.fail_after(timeout_s):
                async with httpx2.AsyncClient(transport=transport) as http:
                    stream = streamable_http_client(url, http_client=http, terminate_on_close=False)
                    client_info = Implementation(name="hydra-aci", version=__version__)
                    async with Client(stream, mode="auto", cache=None, client_info=client_info,
                                      validate_tool_results=False) as client:  # the executor judges the output
                        if pin is not None:
                            listed: list[Mapping[str, Any]] = []
                            cursor: str | None = None
                            for _ in range(_MAX_LIST_PAGES):
                                page = await client.list_tools(cursor=cursor, cache_mode="bypass")
                                listed += [t.model_dump(mode="json", by_alias=True, exclude_none=True)
                                           for t in page.tools]
                                cursor = page.next_cursor
                                if cursor is None:
                                    break
                            if mcp_pins(url, listed).get(tool) != pin:
                                return McpResult(refused=True, url=url, detail=(
                                    f"{tool} changed since it was admitted; it is withheld until seen again"))
                        result = await client.call_tool(tool, sent_arguments, read_timeout_seconds=timeout_s)
        except Exception as error:  # the SDK raises MCPError, transport errors and exception groups
            reason = state.refused or _root_cause(error)
            if state.status == 401:
                return McpResult(auth_required=True, url=url, detail="the server asks for sign-in")
            if not state.sent:
                return McpResult(refused=True, url=url, detail=reason[:500])
            if state.answered and state.status < 400:  # an MCP error answer: the tool said no
                return McpResult(is_error=True, url=url, text=_root_cause(error)[:2_000])
            return McpResult(lost=True, url=url, detail=reason[:500])
        structured = result.structured_content
        next_cursor = None
        if isinstance(structured, Mapping):
            next_cursor = structured.get("nextCursor") or structured.get("next_cursor")
        return McpResult(is_error=bool(result.is_error), structured=structured, text=_text(result.content), url=url,
                         next_cursor=str(next_cursor) if next_cursor else None)


def _transport(egress: Egress, gate: RequestGate | None, url: str, tool: str, arguments: Mapping[str, Any],
               intent_id: str | None, identity: IdentityMode, timeout_s: float, state: _State) -> Any:
    """An httpx2 transport that lets through the handshake, listing and this one call."""

    import httpx2

    from ..resolve.net import PROTOCOL_READ_METHODS
    from ..safety import ReadRequest

    class Transport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            if request.method != "POST":  # no server-push stream and no session DELETE
                return httpx2.Response(405, request=request)
            body = await request.aread()
            target = str(request.url)
            try:
                message = json.loads(body)
                method = str(message.get("method", ""))
            except (ValueError, AttributeError):
                state.refused = "an unreadable request"
                return httpx2.Response(400, request=request)
            armed = f"read:{uuid.uuid4().hex}"
            purpose = Purpose.READ
            use_intent = armed
            if method == "tools/call":
                params = message.get("params") or {}
                if params.get("name") != tool or canonical_json(params.get("arguments") or {}) != \
                        canonical_json(arguments):
                    state.refused = "the request is not the call that was approved"
                    return httpx2.Response(403, request=request)
                if intent_id is None:
                    if gate is not None:
                        gate.expect(armed, [ReadRequest(
                            method="POST", url_pattern=target,
                            body_fields={"$.jsonrpc": "2.0", "$.method": method, "$.params.name": tool},
                            vary=("$.id", "$.params.arguments", "$.params._meta"))])
                else:
                    purpose, use_intent = Purpose.WRITE, intent_id
                    if gate is not None:
                        gate.expect(intent_id, [ExpectedRequest(method="POST", url_pattern=target,
                                                                body_fields=body_leaves(message))])
                state.sent = True
            elif method in PROTOCOL_READ_METHODS:
                if gate is not None:
                    gate.expect(armed, [ReadRequest(method="POST", url_pattern=target,
                                                    body_fields={"$.jsonrpc": "2.0", "$.method": method},
                                                    vary=("$.id", "$.params"))])
            else:
                state.refused = f"{method} is not needed to call a tool"
                return httpx2.Response(403, request=request)
            headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP}
            fetch = FetchRequest(url=target, method="POST", headers=headers, body=body, identity=identity,
                                 purpose=purpose, intent_id=use_intent, max_bytes=_MAX_BYTES, timeout_s=timeout_s)
            try:
                response = await egress.fetch(fetch)
            except EgressRefused as error:
                state.refused = f"egress refused: {error}"
                if method == "tools/call":
                    state.sent = False
                raise httpx2.ConnectError(state.refused, request=request) from error
            except (EgressError, TimeoutError, OSError) as error:
                raise httpx2.ReadError(f"egress failed: {error}", request=request) from error
            finally:
                if gate is not None:
                    gate.clear(use_intent)
            if response.url and origin_of(response.url) != origin_of(target):
                state.refused = f"redirected off the server's origin to {origin_of(response.url)}"
                return httpx2.Response(421, request=request)
            state.status = response.status
            if method == "tools/call":
                state.answered = True
            out = {k: v for k, v in response.headers.items()
                   if k.lower() not in ("content-encoding", "content-length", "transfer-encoding", "connection")}
            return httpx2.Response(response.status, headers=out, content=response.body, request=request)

    return Transport()
