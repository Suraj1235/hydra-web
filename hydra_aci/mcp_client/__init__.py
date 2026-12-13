"""Persistent-pool, multi-transport MCP client (Task 10).

This package is the net-new home for the upstream MCP broker's connection
lifecycle. ``hydra_aci.mcp_app_bridge`` remains the authoritative facade
(``MCPAppSpec``, trust wiring, capability compilation) through Wave 0/1; the
transport and pooling pieces below are the seams the bridge will eventually
delegate to once they are implemented, without changing any of
``hydra_aci.mcp_app_bridge``'s public names.
"""

from __future__ import annotations

from .client import MCPClient
from .pool import (
    DEFAULT_AUTH_SCOPE,
    ConnectionPool,
    MCPPoolTrustError,
    PooledConnection,
    PoolKey,
)
from .transports import (
    MCPTransportError,
    StdioTransport,
    StreamableHttpTransport,
    Transport,
    transport_for_spec,
)

__all__ = [
    "ConnectionPool",
    "DEFAULT_AUTH_SCOPE",
    "MCPClient",
    "MCPPoolTrustError",
    "MCPTransportError",
    "PooledConnection",
    "PoolKey",
    "StdioTransport",
    "StreamableHttpTransport",
    "Transport",
    "transport_for_spec",
]
