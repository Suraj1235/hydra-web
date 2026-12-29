"""The official MCP SDK client, with every HTTP request sent through :class:`Egress`.

Why a transport adapter (BUILD decision 7, "no own clients"): the SDK speaks
both eras (``server/discover`` for 2026-07-28, falling back to ``initialize``
for 2025-11-25) and handles JSON and event-stream replies; we replace only its
HTTP layer. Discovery may list, never call: any other JSON-RPC method is
refused here. Server-initiated GET streams and session DELETE are not used.

Listing is a read that must use POST. Given the egress's commit gate, the
listing arms one narrow read approval per listing method for that endpoint and
clears it afterwards; nothing else passes because of it.

Importing this module needs the ``mcp`` extra.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation

from ..._version import __version__
from ..ports import Egress, EgressError, EgressRefused, FetchRequest, Purpose, RateLimiter, RequestGate
from ..schema import IdentityMode, constants, origin_of, server_id
from .mcp_servers import mcp_pins
from .net import PROTOCOL_READ_METHODS, is_protocol_read, secure_endpoint

_HOP_BY_HOP = frozenset({"host", "content-length", "connection", "accept-encoding", "user-agent", "transfer-encoding"})
_MAX_PAGES = 100
_HANDSHAKE = frozenset({"server/discover", "initialize"})
HANDSHAKE_MAX_BYTES = 256 * constants.KIB  # §12.1.3: a probe is bounded
PROBE_TIMEOUT_S = 15.0
PROBE_PATHS = ("/mcp", "", "/sse", "/api/mcp")  # "" is the address as given (SCH-53)
_CLIENT = Implementation(name="hydra-aci", version=__version__)


class EgressTransport(httpx2.AsyncBaseTransport):
    """An httpx2 transport that is nothing but :meth:`Egress.fetch`."""

    def __init__(self, egress: Egress, *, timeout_s: float, identity: IdentityMode = IdentityMode.AGENT,
                 limiter: RateLimiter | None = None, site: str = "") -> None:
        self.egress = egress
        self.timeout_s = timeout_s
        self.identity = identity
        self.limiter = limiter
        self.site = site
        self.refused = ""
        self.status = 0
        self.challenge = ""  # WWW-Authenticate of a 401

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.method != "POST":  # no server-push stream and no session DELETE during discovery
            return httpx2.Response(405, request=request)
        body = await request.aread()
        url = str(request.url)
        fetch = FetchRequest(
            url=url, method="POST",
            headers={k: v for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP},
            body=body, identity=self.identity, purpose=Purpose.DISCOVERY,
            max_bytes=HANDSHAKE_MAX_BYTES if _method_of(body) in _HANDSHAKE else 4 * constants.MIB,
            timeout_s=self.timeout_s,
        )
        if not is_protocol_read(fetch):
            self.refused = "discovery lists tools and never calls them"
            return httpx2.Response(403, request=request)
        if self.limiter is not None:
            await self.limiter.acquire(self.site, self.identity)
        try:
            response = await self.egress.fetch(fetch)
        except EgressRefused as error:
            self.refused = str(error)
            raise httpx2.ConnectError(f"egress refused: {error}", request=request) from error
        except (EgressError, TimeoutError, OSError) as error:
            raise httpx2.ReadError(f"egress failed: {error}", request=request) from error
        if response.url and origin_of(response.url) != origin_of(url):
            self.refused = f"redirected off the server's origin to {origin_of(response.url)}"
            return httpx2.Response(421, request=request)
        self.status = response.status
        headers = {k: v for k, v in response.headers.items()
                   if k.lower() not in ("content-encoding", "content-length", "transfer-encoding", "connection")}
        if response.status == 401:
            self.challenge = next((v for k, v in headers.items() if k.lower() == "www-authenticate"), "")
        return httpx2.Response(response.status, headers=headers, content=response.body, request=request)


def _method_of(body: bytes) -> str:
    try:
        message = json.loads(body)
    except ValueError:
        return ""
    return str(message.get("method", "")) if isinstance(message, dict) else ""


@dataclass(frozen=True)
class McpListing:
    """What one server offers, as listed; nothing here has been admitted."""

    url: str
    server_id: str
    protocol_version: str = ""
    server_name: str = ""
    tools: tuple[Mapping[str, Any], ...] = ()
    pages: int = 0
    truncated: bool = False
    auth_required: bool = False
    resource_metadata: str = ""
    error: str = ""
    status: int = 0  # the last HTTP status, for probing
    scopes: tuple[str, ...] = ()  # from the 401 challenge
    authorization_servers: tuple[str, ...] = ()  # from protected-resource metadata

    @property
    def pins(self) -> dict[str, str]:
        """``name -> tool_pin``: what admission records and every later connection compares."""

        return mcp_pins(self.url, self.tools)


@dataclass
class _Collected:
    tools: list[Mapping[str, Any]] = field(default_factory=list)
    pages: int = 0
    truncated: bool = False
    version: str = ""
    name: str = ""


def _arm(gate: RequestGate, url: str, intent: str) -> None:
    """Approve exactly the listing methods, POSTed to this endpoint, as reads."""

    from ..safety import ReadRequest

    gate.expect(intent, [ReadRequest(method="POST", url_pattern=url,
                                     body_fields={"$.jsonrpc": "2.0", "$.method": method},
                                     vary=("$.id", "$.params")) for method in sorted(PROTOCOL_READ_METHODS)])


def _challenge_value(challenge: str, name: str) -> str:
    marker = f'{name}="'
    if marker not in challenge:
        return ""
    return challenge.split(marker, 1)[1].split('"', 1)[0]


def _resource_metadata(challenge: str) -> str:
    url = _challenge_value(challenge, "resource_metadata")
    return url if urlsplit(url).scheme in ("http", "https") else ""


def _strings(value: Any, limit: int = 20) -> tuple[str, ...]:
    items = value if isinstance(value, list) else ()
    return tuple(str(v)[:2000] for v in items[:limit] if isinstance(v, str))


async def protected_resource(egress: Egress, url: str, *, hint: str = "",
                             timeout_s: float = 10.0) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """``(metadata URL, authorization servers, scopes)`` of a protected server (RFC 9728).

    Why both places: the MCP authorization spec requires clients to read the URL
    the 401 names, and otherwise the well-known URI with the server's path, then
    without it. Metadata naming another resource is not used (RFC 9728 §3.3).
    Nothing here signs in.
    """

    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    candidates = [hint] if hint else [f"{origin}/.well-known/oauth-protected-resource{path}",
                                      f"{origin}/.well-known/oauth-protected-resource"]
    for candidate in dict.fromkeys(candidates):
        try:
            response = await egress.fetch(FetchRequest(url=candidate, headers={"Accept": "application/json"},
                                                       purpose=Purpose.DISCOVERY, timeout_s=timeout_s,
                                                       max_bytes=HANDSHAKE_MAX_BYTES, max_redirects=0))
            document = json.loads(response.body) if response.status == 200 else None
        except (EgressRefused, EgressError, TimeoutError, OSError, ValueError):
            continue
        if not isinstance(document, Mapping):
            continue
        resource = str(document.get("resource") or "")
        if urlsplit(resource).scheme not in ("http", "https") or origin_of(resource) != origin_of(url):
            continue
        return candidate, _strings(document.get("authorization_servers")), _strings(document.get("scopes_supported"))
    return "", (), ()


async def find_server(egress: Egress, address: str, *, identity: IdentityMode = IdentityMode.AGENT,
                      limiter: RateLimiter | None = None, site: str = "",
                      gate: RequestGate | None = None) -> McpListing:
    """The endpoint behind an address a person gave: ``/mcp``, the path, ``/sse``, ``/api/mcp``.

    At most four probes of 15 seconds each (§12.1.3). The first that lists, or
    that asks for sign-in, is the server; the deprecated HTTP+SSE stream is
    reported as unsupported rather than half supported.
    """

    if "://" not in address:
        address = f"https://{address}"
    parts = urlsplit(address)
    origin = f"{parts.scheme}://{parts.netloc}"
    given = address.split("#", 1)[0]
    candidates = list(dict.fromkeys(origin + p if p else given for p in PROBE_PATHS))[:4]
    if not secure_endpoint(address):
        return McpListing(url=address, server_id=server_id(address), error="an MCP server must use HTTPS")
    tried: list[str] = []
    legacy = ""
    last = McpListing(url=address, server_id=server_id(address), error="no endpoint answered")
    for candidate in candidates:
        listing = await list_tools(egress, candidate, timeout_s=PROBE_TIMEOUT_S, identity=identity,
                                   limiter=limiter, site=site, gate=gate)
        tried.append(urlsplit(candidate).path or "/")
        if not listing.error or listing.auth_required:
            return listing
        if listing.status == 405 and urlsplit(candidate).path.rstrip("/").endswith("/sse"):
            legacy = "; an SSE endpoint answers only GET (deprecated HTTP+SSE, not supported)"
        last = listing
    return replace(last, url=address, server_id=server_id(address),
                   error=f"unreachable after {', '.join(tried)}{legacy}: {last.error}"[:500])


async def _collect(client: Client, max_tools: int, found: _Collected) -> None:
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        result = await client.list_tools(cursor=cursor, cache_mode="bypass")
        found.pages += 1
        found.tools.extend(tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in result.tools)
        cursor = result.next_cursor
        if cursor is None:
            break
        if cursor in seen or found.pages >= _MAX_PAGES or len(found.tools) >= max_tools:
            found.truncated = True
            break
        seen.add(cursor)


async def list_tools(egress: Egress, url: str, *, timeout_s: float = 20.0, max_tools: int = 200,
                     identity: IdentityMode = IdentityMode.AGENT, limiter: RateLimiter | None = None,
                     site: str = "", gate: RequestGate | None = None) -> McpListing:
    """Connect (either era), walk every ``tools/list`` page, and disconnect."""

    identifier = server_id(url)
    transport = EgressTransport(egress, timeout_s=timeout_s, identity=identity, limiter=limiter, site=site)
    found = _Collected()
    intent = f"discovery:{identifier}:{uuid4().hex}"  # concurrent listings never clear each other
    try:
        if gate is not None:
            _arm(gate, url, intent)
        with anyio.fail_after(timeout_s):
            async with httpx2.AsyncClient(transport=transport) as http:
                stream = streamable_http_client(url, http_client=http, terminate_on_close=False)
                async with Client(stream, mode="auto", cache=None, client_info=_CLIENT) as client:
                    found.version = client.protocol_version
                    info = client.server_info
                    found.name = info.name if info else ""
                    await _collect(client, max_tools, found)
    except Exception as error:  # the SDK raises MCPError, transport errors and exception groups
        reason = transport.refused or (f"HTTP {transport.status}" if transport.status >= 400 else
                                       f"{type(error).__name__}: {error}")
        listing = McpListing(url=url, server_id=identifier, error=reason[:300], status=transport.status,
                             auth_required=transport.status == 401,
                             resource_metadata=_resource_metadata(transport.challenge),
                             scopes=tuple(_challenge_value(transport.challenge, "scope").split()[:50]))
    else:
        listing = McpListing(url=url, server_id=identifier, protocol_version=found.version, server_name=found.name,
                             tools=tuple(found.tools[:max_tools]), pages=found.pages, status=transport.status,
                             truncated=found.truncated or len(found.tools) > max_tools)
    finally:
        if gate is not None:
            gate.clear(intent)
    if listing.auth_required:  # read what sign-in would need, without signing in
        metadata, servers, scopes = await protected_resource(egress, url, hint=listing.resource_metadata,
                                                             timeout_s=min(10.0, timeout_s))
        listing = replace(listing, resource_metadata=metadata or listing.resource_metadata,
                          authorization_servers=servers, scopes=listing.scopes or scopes)
    return listing
