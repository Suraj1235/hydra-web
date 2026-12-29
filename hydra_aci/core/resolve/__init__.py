"""L4 discovery, L3 request templating and the static read rung (§12, §14.6, §15).

What it does: turns what a site declares (MCP, WebMCP, UCP, OpenAPI, GraphQL,
A2A, api-catalog, llms.txt, sitemaps, feeds, wp-json) and what its own pages
request into :class:`~hydra_aci.core.schema.Capability` records, and reads
static pages and local files without ever serving a wall or a script shell as
content. Every request goes through the :class:`~hydra_aci.core.ports.Egress`
port. The MCP client (``resolve.mcp_transport``: ``list_tools``, ``find_server``
for an address a person gives) needs the ``mcp`` extra and is imported only
when a server is found.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .bind import BindOutcome, Column, FieldBinding, bind_column, bind_snapshot, bind_views
from .catalogs import OFFICIAL_MCP_REGISTRY
from .commerce import authority_binds
from .derived import PageSources, extract, find_source
from .discover import DiscoveryService, DiscoveryStore
from .names import NameMapper
from .net import PROTOCOL_READ_METHODS, is_graphql_query, is_protocol_read, secure_endpoint
from .read import StaticRead, StaticReader, error_body
from .records import pin_of
from .register import Registration, register
from .template import TemplateContext, TrafficTemplater, skip_reason
from .walls import Wall, detect_wall, shell_reason
from .widget import Operation, WidgetUse, infer_operation

__all__ = [
    "OFFICIAL_MCP_REGISTRY", "PROTOCOL_READ_METHODS", "BindOutcome", "Column", "DiscoveryService",
    "DiscoveryStore", "FieldBinding", "NameMapper", "Operation", "PageSources", "Registration", "StaticRead",
    "StaticReader", "TemplateContext", "TrafficTemplater", "Wall", "WidgetUse", "authority_binds", "bind_column",
    "bind_snapshot", "bind_views", "detect_wall", "error_body", "extract", "find_source", "infer_operation",
    "is_graphql_query", "is_protocol_read", "pin_of", "register", "secure_endpoint", "shell_reason",
    "skip_reason",
]

if TYPE_CHECKING:  # mypy proves the port implementations
    from .. import ports

    def _conforms(discovery: DiscoveryService, templater: TrafficTemplater) -> tuple[ports.Discovery,
                                                                                     ports.RequestTemplater]:
        return discovery, templater
