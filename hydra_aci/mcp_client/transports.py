"""Wire-level MCP transports.

This module implements the seam a persistent :class:`~hydra_aci.mcp_client.
pool.ConnectionPool` connection is built on top of: a small, uniform surface
that knows how to speak one wire protocol to one upstream MCP server process
or endpoint, independent of trust/pooling concerns (those live in
:mod:`hydra_aci.mcp_client.pool` and :mod:`hydra_aci.mcp_client.client`).

* :class:`Transport` -- the ``Protocol`` every transport implements.
* :class:`StdioTransport` -- wraps one long-lived child process. It reuses
  the exact newline-delimited JSON-RPC framing that
  ``hydra_aci.mcp_app_bridge.MCPAppClient._request`` speaks and the
  pre-launch identity re-validation / safe-env construction that
  ``hydra_aci.mcp_app_bridge._MCPProcessContext`` performs, except the
  process is spawned exactly once (in :meth:`StdioTransport.initialize`) and
  reused by every subsequent ``list_tools``/``call_tool`` instead of being
  spawned per call.
* :class:`StreamableHttpTransport` -- the net-new transport: HTTP POST for
  JSON-RPC requests, where the response is either a single JSON document or
  a ``text/event-stream`` (SSE) stream carrying the eventual JSON-RPC
  response (and any server-initiated notifications) for that request, per
  the MCP Streamable HTTP transport spec. Honors the ``Mcp-Session-Id``
  response header (echoed back on subsequent requests) and sends an
  ``MCP-Protocol-Version`` header.

Security note (binding on every implementation here): a transport never
decides trust -- it only ever re-validates that the live
:class:`~hydra_aci.mcp_app_bridge.MCPAppSpec` identity still matches the
:class:`~hydra_aci.trust.MCPTrustDecision` it was constructed with,
immediately before it does anything that talks to the outside world
(launching a process / issuing a request), exactly mirroring the existing
pre-launch check in ``hydra_aci.mcp_app_bridge._MCPProcessContext.__aenter__``.
The pool (Wave 2) re-validates again on every checkout; this is a second,
belt-and-suspenders check at the point the transport actually acts. The
child process environment a ``StdioTransport`` launches with is always built
via ``hydra_aci.mcp_app_bridge.build_child_environment`` -- never
``os.environ.copy()``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable

import httpx

from ..mcp_app_bridge import MCPAppSpec, build_child_environment
from ..trust import MCPArtifactVerificationError, MCPTrustDecision, MCPTrustSubject

_PROTOCOL_VERSION = "2025-11-25"

#: Revisions of the MCP protocol this client knows how to speak. A server
#: that answers ``initialize`` with anything outside this set (or with no
#: ``protocolVersion`` at all) has broken its half of the handshake and is
#: treated as DEAD -- serving nothing beats speaking a protocol we do not
#: understand.
_SUPPORTED_PROTOCOL_VERSIONS = frozenset(
    {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
)

#: Identity every transport announces in ``initialize``. The MCP spec makes
#: ``capabilities`` and ``clientInfo`` REQUIRED members of ``initialize``'s
#: params, and every server built on the official SDK validates them --
#: omitting either gets a ``-32603 invalid_type`` back and the session never
#: opens. Measured live against the published
#: ``@modelcontextprotocol/server-memory`` and ``-server-filesystem``:
#: ``StdioTransport`` sent ``protocolVersion`` alone and BOTH servers refused
#: to initialize. ``_initialize_params()`` below is the ONE definition both
#: transports send, so the two handshakes cannot drift apart again.
_CLIENT_INFO = {"name": "hydra-aci", "version": "1"}


class MCPTransportError(RuntimeError):
    """Raised when a transport cannot establish or maintain a connection."""


def _initialize_params() -> Dict[str, Any]:
    """The ``initialize`` params every transport sends (one definition)."""

    return {
        "protocolVersion": _PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": dict(_CLIENT_INFO),
    }


def _negotiated_protocol_version(result: Dict[str, Any], app_name: str) -> str:
    """Read the server's answer to our proposed ``protocolVersion``.

    Negotiation means adopting what the SERVER returned; echoing our own
    proposal back into the session state is an inert negotiation, which is
    worse than none because it reads as negotiated.
    """

    version = result.get("protocolVersion") if isinstance(result, dict) else None
    if not isinstance(version, str) or not version:
        raise MCPTransportError(
            f"MCP app {app_name!r} completed initialize without a protocolVersion"
        )
    if version not in _SUPPORTED_PROTOCOL_VERSIONS:
        supported = ", ".join(sorted(_SUPPORTED_PROTOCOL_VERSIONS))
        raise MCPTransportError(
            f"MCP app {app_name!r} negotiated unsupported protocol version "
            f"{version!r} (supported: {supported})"
        )
    return version


@runtime_checkable
class Transport(Protocol):
    """Uniform async wire-protocol surface for one upstream MCP connection.

    Implementations own exactly one live connection (one child process, or
    one HTTP+SSE session) and speak MCP JSON-RPC over it. They hold no trust
    or pooling logic -- that is the caller's (``ConnectionPool``/
    ``MCPClient``) responsibility.
    """

    async def initialize(self) -> Dict[str, Any]:
        """Perform the MCP ``initialize`` handshake and return ``serverInfo``."""
        ...

    async def list_tools(self) -> List[Dict[str, Any]]:
        """Return the upstream server's ``tools/list`` catalog."""
        ...

    async def list_resources(self) -> List[Dict[str, Any]]:
        """Return the server's ``resources/list``. Takes NO arguments."""
        ...

    async def list_prompts(self) -> List[Dict[str, Any]]:
        """Return the server's ``prompts/list``. Takes NO arguments."""
        ...

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Invoke ``tools/call`` for ``name`` with ``arguments`` and return the result."""
        ...

    async def close(self) -> None:
        """Tear down the underlying connection (process/socket/session)."""
        ...


def _revalidate_identity(spec: MCPAppSpec, decision: MCPTrustDecision, *, when: str) -> MCPTrustSubject:
    """Recompute ``spec``'s live trust subject and compare it to ``decision``.

    Raises :class:`~hydra_aci.trust.MCPArtifactVerificationError` on drift.
    Returns the freshly computed subject so callers can use its normalized
    ``command``/``working_directory`` for the actual launch.
    """

    current_subject = spec.trust_subject()
    if current_subject.identity_id != decision.subject.identity_id:
        raise MCPArtifactVerificationError(
            f"trusted MCP app {spec.name!r} artifact changed before {when}"
        )
    return current_subject


#: Ceiling on ONE newline-delimited JSON-RPC line from a stdio child.
#:
#: ``asyncio.create_subprocess_exec`` hands stdout a ``StreamReader`` with the
#: 64 KiB default, and ``readline()`` past it raises a bare
#: ``ValueError('Separator is found, but chunk is longer than limit')``.
#: MEASURED LIVE: ``npx -y @cyanheads/git-mcp-server`` and
#: ``npx -y open-meteo-mcp-server`` both answer ``tools/list`` with a single
#: line past 64 KiB, so Hydra reported two working published servers as
#: UNREACHABLE with an asyncio error nothing upstream could attribute. A large
#: tool catalog is ordinary; the limit was ours.
#:
#: This is still a BOUND (consequence 3) -- a hostile child cannot make Hydra
#: buffer without end, it can only make it fail loudly at 8 MiB naming the app
#: and the number.
DEFAULT_MAX_LINE_BYTES = 8 * 1024 * 1024

#: How many un-parseable stdout lines are skipped before a child is abandoned.
#:
#: The MCP spec reserves a stdio server's stdout for JSON-RPC, and plenty of
#: published servers print a banner there anyway. MEASURED LIVE: ``npx -y
#: time-mcp`` prints a startup line, and the whole handshake died with
#: ``JSONDecodeError: Expecting value: line 1 column 1`` -- a working server
#: lost to one line of ASCII art. A wall is a defect even when the other side
#: built it.
#:
#: BOUNDED, because "skip what you cannot parse" without a ceiling is a
#: transport that reads a hostile child forever: past this many junk lines the
#: transport names the app and the first junk line and gives up.
MAX_NON_JSON_LINES = 64

#: How much of a dead child's stderr is drained before giving up on it, and
#: how much of that is kept. Both bounded; see ``StdioTransport._stderr_tail``.
MAX_STDERR_TAIL_BYTES = 256 * 1024
STDERR_TAIL_CHARS = 1500


class StdioTransport:
    """Persistent stdio JSON-RPC transport.

    Wraps one long-lived child process using the same newline-delimited
    JSON-RPC framing as ``hydra_aci.mcp_app_bridge.MCPAppClient._request`` and
    the launch behavior of ``hydra_aci.mcp_app_bridge._MCPProcessContext``
    (including the pre-launch identity re-validation and the safe-env
    construction via ``build_child_environment``), except the process is
    started once by :meth:`initialize` and reused by every subsequent
    :meth:`list_tools`/:meth:`call_tool` instead of being spawned per call.
    """

    def __init__(
        self,
        spec: MCPAppSpec,
        decision: MCPTrustDecision,
        *,
        timeout: float = 8.0,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    ) -> None:
        self.spec = spec
        self.decision = decision
        self.timeout = timeout
        self.max_line_bytes = int(max_line_bytes)
        if self.max_line_bytes <= 0:
            raise ValueError("max_line_bytes must be positive")
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._protocol_version: Optional[str] = None
        self._next_id = 1

    @property
    def protocol_version(self) -> Optional[str]:
        """The protocol revision the server negotiated, once ``initialize`` ran."""

        return self._protocol_version

    async def initialize(self) -> Dict[str, Any]:
        if self._proc is None:
            await self._launch()
        result = await self._request("initialize", _initialize_params())
        self._protocol_version = _negotiated_protocol_version(result, self.spec.name)
        await self._notify("notifications/initialized", {})
        return result

    async def list_tools(self) -> List[Dict[str, Any]]:
        self._require_started()
        response = await self._request("tools/list", {})
        tools = response.get("tools") if isinstance(response, dict) else None
        return [tool for tool in tools or [] if isinstance(tool, dict)]

    async def list_resources(self) -> List[Dict[str, Any]]:
        """``resources/list`` -- the argument-free way to prove a server answers.

        BINDING COUNCIL RULING (O4): a probe may call only zero-required-args
        tools, because "inventing an argument makes verification a side effect".
        A server whose every tool demands input -- MEASURED on DeepWiki, where
        all three tools require `repoName` -- would then be unprovable.
        `resources/list` and `prompts/list` take NO arguments and are read-only
        by definition, so they answer "is this server alive and responding"
        without the probe choosing any input at all.
        """
        self._require_started()
        response = await self._request("resources/list", {})
        items = response.get("resources") if isinstance(response, dict) else None
        return [item for item in items or [] if isinstance(item, dict)]

    async def list_prompts(self) -> List[Dict[str, Any]]:
        """``prompts/list`` -- the second argument-free liveness proof."""
        self._require_started()
        response = await self._request("prompts/list", {})
        items = response.get("prompts") if isinstance(response, dict) else None
        return [item for item in items or [] if isinstance(item, dict)]

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._require_started()
        return await self._request(
            "tools/call",
            {"name": name, "arguments": dict(arguments or {})},
        )

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.stdin is not None:
            try:
                proc.stdin.close()
                await proc.stdin.wait_closed()
            except Exception:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()

    def _require_started(self) -> None:
        if self._proc is None:
            raise MCPTransportError(
                f"MCP app {self.spec.name!r} transport used before initialize()"
            )

    async def _launch(self) -> None:
        if self.spec.missing_env:
            missing = ", ".join(self.spec.missing_env)
            raise MCPTransportError(
                f"MCP app {self.spec.name!r} is missing required env: {missing}"
            )
        current_subject = _revalidate_identity(self.spec, self.decision, when="launch")
        env = build_child_environment(self.spec, self.decision)
        self._proc = await asyncio.create_subprocess_exec(
            current_subject.command or self.spec.command,
            *self.spec.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=current_subject.working_directory,
            # Without this the reader keeps asyncio's 64 KiB default and any
            # server with a big tool catalog is unreachable. See
            # DEFAULT_MAX_LINE_BYTES.
            limit=self.max_line_bytes,
        )

    async def _stderr_tail(self) -> str:
        """Why the child died -- from the END of its stderr, not the start.

        MEASURED LIVE: ``uvx`` prints megabytes of "Downloading lxml (3.8MiB)"
        before the server it installed crashes on an ImportError. Reading the
        first 4 KiB reported the download banner as the cause of death for
        four official servers -- an unactionable message dressed as a
        diagnosis. Bounded at :data:`MAX_STDERR_TAIL_BYTES` read and
        :data:`STDERR_TAIL_CHARS` kept, so a chatty child cannot make this
        unbounded either.
        """

        proc = self._proc
        if proc is None or proc.stderr is None:
            return ""
        collected = bytearray()
        try:
            while len(collected) < MAX_STDERR_TAIL_BYTES:
                chunk = await asyncio.wait_for(proc.stderr.read(8192), timeout=0.4)
                if not chunk:
                    break
                collected.extend(chunk)
        except Exception:  # noqa: BLE001 - whatever arrived is what we report
            pass
        text = bytes(collected).decode("utf-8", errors="replace").strip()
        if len(text) > STDERR_TAIL_CHARS:
            text = "...(truncated)... " + text[-STDERR_TAIL_CHARS:]
        return text

    async def _notify(self, method: str, params: Dict[str, Any]) -> None:
        """Write a JSON-RPC notification (no ``id``, so no response to read).

        Mirrors the ``notifications/initialized`` lifecycle write Hydra's
        HTTP MCP caller already performs in
        ``hydra_aci.action_executor`` (``json={"jsonrpc": "2.0",
        "method": "notifications/initialized"}``).
        """

        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params:
            payload["params"] = params
        proc.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        await proc.stdin.drain()

    async def _request(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        proc = self._proc
        assert proc is not None
        req_id = self._next_id
        self._next_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        await proc.stdin.drain()

        assert proc.stdout is not None
        deadline = asyncio.get_running_loop().time() + self.timeout
        skipped: List[str] = []
        while True:
            remaining = max(0.01, deadline - asyncio.get_running_loop().time())
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
            except ValueError as exc:
                # asyncio's own limit error. Re-raised as an MCP error so the
                # app and the bound are NAMED -- a bare ValueError out of the
                # stdlib is unattributable at every layer above this one.
                raise MCPTransportError(
                    f"MCP app {self.spec.name!r} sent a JSON-RPC line past the "
                    f"{self.max_line_bytes}-byte stdio line limit: {exc}"
                ) from None
            if not line:
                detail = await self._stderr_tail()
                raise MCPTransportError(
                    f"MCP app {self.spec.name!r} closed stdout before response: {detail}"
                )
            try:
                message = json.loads(line.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                # A banner, a log line, an npm warning. Skipped, but COUNTED --
                # see MAX_NON_JSON_LINES.
                skipped.append(line.decode("utf-8", errors="replace").strip()[:200])
                if len(skipped) > MAX_NON_JSON_LINES:
                    raise MCPTransportError(
                        f"MCP app {self.spec.name!r} wrote {len(skipped)} lines to stdout "
                        f"without framing one JSON-RPC message (limit "
                        f"{MAX_NON_JSON_LINES}); first was: {skipped[0]!r}"
                    ) from None
                continue
            if not isinstance(message, dict):
                skipped.append(str(message)[:200])
                if len(skipped) > MAX_NON_JSON_LINES:
                    raise MCPTransportError(
                        f"MCP app {self.spec.name!r} framed {len(skipped)} non-object "
                        f"JSON values instead of a JSON-RPC message; first was: "
                        f"{skipped[0]!r}"
                    ) from None
                continue
            if message.get("id") != req_id:
                if "method" in message:
                    continue
                if message.get("id") is None and not message.get("error"):
                    # An id-less result carries no answer to any request:
                    # JSON-RPC forbids replying to a notification, but naive
                    # servers answer our ``notifications/initialized`` anyway.
                    # Skipping it keeps the stream in sync; an id-less ERROR
                    # is the server failing loudly and is never swallowed.
                    continue
                if message.get("error"):
                    raise MCPTransportError(str(message["error"]))
                raise MCPTransportError(
                    f"MCP app {self.spec.name!r} returned mismatched response id"
                )
            if message.get("error"):
                raise MCPTransportError(str(message["error"]))
            result = message.get("result")
            return result if isinstance(result, dict) else {}


class StreamableHttpTransport:
    """Streamable-HTTP + SSE MCP transport (net-new, no prior implementation).

    Issues JSON-RPC requests as HTTP POSTs against ``spec.url``. Per the MCP
    Streamable HTTP transport spec, the server may answer either with a
    single ``application/json`` document containing the JSON-RPC response,
    or with a ``text/event-stream`` (SSE) stream that carries the eventual
    JSON-RPC response for that request (identified by matching ``id``) plus
    any server-initiated notifications along the way. The transport honors
    an ``Mcp-Session-Id`` response header by echoing it back on subsequent
    requests, and sends an ``MCP-Protocol-Version`` header once the session
    has completed ``initialize``.

    An ``httpx.AsyncClient`` may be injected via ``http_client`` (used by
    tests to attach an ``httpx.MockTransport`` double); otherwise a private
    client is created lazily and owned/closed by this transport.

    ``extra_headers`` carries per-session request headers the CALLER resolved
    -- in practice the ``Authorization: Bearer ...`` that
    :mod:`hydra_aci.mcp_admission` reads out of the H6 vault. It is a
    constructor argument and never a field of :class:`MCPAppSpec` on purpose:
    a spec is the thing that gets rendered into reports (``to_safe_dict``) and
    hashed into a durable trust identity, and O4-D4 forbids a secret ever
    reaching a config file. Headers live only on the live transport instance.
    """

    def __init__(
        self,
        spec: MCPAppSpec,
        decision: MCPTrustDecision,
        *,
        timeout: float = 8.0,
        http_client: Optional[httpx.AsyncClient] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.spec = spec
        self.decision = decision
        self.timeout = timeout
        self._extra_headers = dict(extra_headers or {})
        self._client = http_client
        self._owns_client = http_client is None
        self._session_id: Optional[str] = None
        self._protocol_version: Optional[str] = None
        self._next_id = 1

    @property
    def protocol_version(self) -> Optional[str]:
        """The protocol revision the server negotiated, once ``initialize`` ran."""

        return self._protocol_version

    async def initialize(self) -> Dict[str, Any]:
        result = await self._request("initialize", _initialize_params())
        self._protocol_version = _negotiated_protocol_version(result, self.spec.name)
        return result

    async def list_tools(self) -> List[Dict[str, Any]]:
        response = await self._request("tools/list", {})
        tools = response.get("tools") if isinstance(response, dict) else None
        return [tool for tool in tools or [] if isinstance(tool, dict)]

    async def list_resources(self) -> List[Dict[str, Any]]:
        """``resources/list`` -- the argument-free way to prove a server answers.

        BINDING COUNCIL RULING (O4): a probe may call only zero-required-args
        tools, because "inventing an argument makes verification a side effect".
        A server whose every tool demands input -- MEASURED on DeepWiki, where
        all three tools require `repoName` -- would then be unprovable.
        `resources/list` and `prompts/list` take NO arguments and are read-only
        by definition, so they answer "is this server alive and responding"
        without the probe choosing any input at all.
        """
        response = await self._request("resources/list", {})
        items = response.get("resources") if isinstance(response, dict) else None
        return [item for item in items or [] if isinstance(item, dict)]

    async def list_prompts(self) -> List[Dict[str, Any]]:
        """``prompts/list`` -- the second argument-free liveness proof."""
        response = await self._request("prompts/list", {})
        items = response.get("prompts") if isinstance(response, dict) else None
        return [item for item in items or [] if isinstance(item, dict)]

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return await self._request(
            "tools/call",
            {"name": name, "arguments": dict(arguments or {})},
        )

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None and self._owns_client:
            await client.aclose()

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def _request(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        _revalidate_identity(self.spec, self.decision, when="request")
        if not self.spec.url:
            raise MCPTransportError(f"MCP app {self.spec.name!r} has no URL configured")
        client = self._ensure_client()
        req_id = self._next_id
        self._next_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        # Caller-resolved headers last: they are the authoritative auth for
        # this session and must not be shadowed by a protocol default.
        headers.update(self._extra_headers)

        response = await client.post(self.spec.url, json=payload, headers=headers)
        response.raise_for_status()
        session_id = response.headers.get("Mcp-Session-Id")
        if session_id:
            self._session_id = session_id

        content_type = response.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            message = await self._read_sse_response(response, req_id)
        else:
            try:
                message = response.json()
            except ValueError as exc:
                raise MCPTransportError(
                    f"MCP app {self.spec.name!r} returned a non-JSON response"
                ) from exc
        return self._extract_result(message, req_id)

    async def _read_sse_response(self, response: httpx.Response, req_id: int) -> Dict[str, Any]:
        event_lines: List[str] = []
        async for line in response.aiter_lines():
            if line == "":
                if not event_lines:
                    continue
                data = "\n".join(event_lines)
                event_lines = []
                try:
                    message = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(message, dict) and message.get("id") == req_id:
                    return message
                # Server-initiated notification (no matching id) -- ignore
                # and keep reading for the actual response.
                continue
            if line.startswith("data:"):
                event_lines.append(line[len("data:") :].lstrip())
            # Other SSE fields (event:, id:, retry:) carry no JSON-RPC
            # payload for this protocol and are intentionally ignored.
        raise MCPTransportError(
            f"MCP app {self.spec.name!r} SSE stream closed before response {req_id}"
        )

    def _extract_result(self, message: Dict[str, Any], req_id: int) -> Dict[str, Any]:
        if not isinstance(message, dict) or message.get("id") != req_id:
            raise MCPTransportError(
                f"MCP app {self.spec.name!r} returned mismatched response id"
            )
        if message.get("error"):
            raise MCPTransportError(str(message["error"]))
        result = message.get("result")
        return result if isinstance(result, dict) else {}


def transport_for_spec(
    spec: MCPAppSpec,
    decision: MCPTrustDecision,
    *,
    timeout: float = 8.0,
    extra_headers: Optional[Dict[str, str]] = None,
) -> "Transport":
    """Select the transport implementation for ``spec.server_type``.

    This is the single place a future transport (e.g. websocket) gets added.

    ``extra_headers`` is only meaningful for the http-family transports (a
    stdio child process has no request headers); it is accepted uniformly so
    a ``ConnectionPool``'s ``transport_factory`` can stay one signature.
    """

    if spec.server_type == "stdio":
        return StdioTransport(spec, decision, timeout=timeout)
    if spec.server_type in {"http", "streamable-http", "sse"}:
        return StreamableHttpTransport(
            spec, decision, timeout=timeout, extra_headers=extra_headers
        )
    raise MCPTransportError(f"Unsupported MCP transport type: {spec.server_type!r}")
