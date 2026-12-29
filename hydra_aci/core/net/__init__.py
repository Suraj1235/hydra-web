"""The network layer: every core request leaves through here (§16.2).

:class:`HttpEgress` for the fetcher, :class:`PinningProxy` with
:func:`launch_options` and :func:`guard_context` for the browser,
:func:`guarded_client` (and :func:`mcp_client_factory` for the MCP SDK) for
protocol libraries, and :class:`AgentIdentity` to sign agent requests.
"""

from __future__ import annotations

from .addresses import AddressGuard, AllowList
from .browser import CHROMIUM_ARGS, CONTEXT_OPTIONS, guard_context, launch_options
from .egress import USER_AGENT, HttpEgress, parse_retry_after
from .identity import AgentIdentity
from .proxy import REFUSAL_HEADER, PinningProxy, Refusal
from .robots import RobotsCache, RobotsRules
from .transport import BoundedDecoder, PinnedTransport, guarded_client, mcp_client_factory

__all__ = [
    "AddressGuard", "AgentIdentity", "AllowList", "BoundedDecoder", "CHROMIUM_ARGS", "CONTEXT_OPTIONS",
    "HttpEgress", "PinnedTransport", "PinningProxy", "REFUSAL_HEADER", "Refusal", "RobotsCache", "RobotsRules", "USER_AGENT",
    "guard_context", "guarded_client", "launch_options", "mcp_client_factory", "parse_retry_after",
]
