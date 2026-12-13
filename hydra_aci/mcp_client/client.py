"""Pooled MCP client facade.

:class:`MCPClient` is the drop-in replacement for
``hydra_aci.mcp_app_bridge.MCPAppClient`` -- same ``list_tools``/``call_tool``
surface, but backed by a persistent, pooled
:class:`~hydra_aci.mcp_client.transports.Transport` instead of spawning a new
process for every call.

Every method obtains its live connection from
``pool.get(spec, decision, auth_scope=auth_scope)`` -- the pool is
responsible for re-validating trust identity on every checkout (see
:meth:`hydra_aci.mcp_client.pool.ConnectionPool.get`) and for reusing the
same live transport across many calls, so this class holds no process or
trust logic of its own.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..mcp_app_bridge import MCPAppSpec
from ..trust import MCPTrustDecision
from .pool import ConnectionPool, DEFAULT_AUTH_SCOPE


class MCPClient:
    """MCP JSON-RPC client that calls through a pooled connection.

    Unlike ``hydra_aci.mcp_app_bridge.MCPAppClient``'s pre-pool behavior
    (which opened and tore down a subprocess per call), every
    :class:`MCPClient` method obtains its connection from
    ``pool.get(spec, decision, auth_scope=auth_scope)`` -- the pool is
    responsible for re-validating trust identity on every checkout (see
    ``hydra_aci.mcp_client.pool.ConnectionPool.get``) and for reusing the
    same live transport across many calls.
    """

    def __init__(
        self,
        spec: MCPAppSpec,
        decision: MCPTrustDecision,
        pool: ConnectionPool,
        *,
        auth_scope: str = DEFAULT_AUTH_SCOPE,
        timeout: float = 8.0,
    ) -> None:
        self.spec = spec
        self.decision = decision
        self.pool = pool
        self.auth_scope = auth_scope
        self.timeout = timeout

    async def list_tools(self) -> List[Dict[str, Any]]:
        connection = await self.pool.get(self.spec, self.decision, auth_scope=self.auth_scope)
        return await connection.transport.list_tools()

    async def call_tool(self, tool_name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        connection = await self.pool.get(self.spec, self.decision, auth_scope=self.auth_scope)
        return await connection.transport.call_tool(tool_name, dict(arguments or {}))
