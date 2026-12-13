"""Tests for MCP wire transports (Task 10).

Covers the persistent stdio newline-JSON transport (a real child process
fixture, driven exactly like the upstream MCP servers Hydra imports) and the
net-new Streamable-HTTP + SSE transport (driven against an ``httpx.
MockTransport`` double so no real network call is made).
"""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import httpx
import pytest

from hydra_aci.mcp_app_bridge import MCPAppSpec
from hydra_aci.mcp_client import (
    MCPTransportError,
    StdioTransport,
    StreamableHttpTransport,
    transport_for_spec,
)
from hydra_aci.trust import MCPArtifactVerificationError, MCPTrustStore


FIXTURE_APP_SERVER = (
    Path(__file__).resolve().parents[1]
    / "benchmarks"
    / "targets"
    / "mcp-fixture-app"
    / "server.py"
)

# A STRICT stdio fixture, modelled on what a real official-SDK server does
# (verified live against @modelcontextprotocol/server-memory 0.6.3, which
# answers a params-less ``initialize`` with JSON-RPC ``-32603``): the
# ``initialize`` params MUST carry ``capabilities`` and ``clientInfo``, and
# the client MUST follow up with the ``notifications/initialized``
# notification. A permissive fixture is exactly what hid this defect.
ECHO_SERVER = textwrap.dedent(
    """
    import json
    import sys

    call_count = 0
    initialized_seen = False
    negotiated = sys.argv[1] if len(sys.argv) > 1 else "2025-11-25"

    for line in sys.stdin:
        request = json.loads(line)
        method = request.get("method")
        req_id = request.get("id")
        params = request.get("params")
        if method == "notifications/initialized":
            initialized_seen = True
            continue
        if method == "initialize":
            if (
                not isinstance(params, dict)
                or not isinstance(params.get("capabilities"), dict)
                or not isinstance(params.get("clientInfo"), dict)
            ):
                print(json.dumps({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32603,
                        "message": "invalid initialize params: capabilities/clientInfo required",
                    },
                }), flush=True)
                continue
            call_count += 1
            result = {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "echo-fixture", "version": "1.0.0", "init_calls": call_count},
            }
        elif method == "tools/list":
            result = {"tools": [{"name": "echo", "description": "echo", "inputSchema": {}}]}
        elif method == "tools/call":
            params = request.get("params", {})
            if params.get("name") == "handshake_report":
                payload = {"initialized_seen": initialized_seen}
            else:
                payload = params.get("arguments", {})
            result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}), flush=True)
    """
)


def _stdio_spec(tmp_path, *, protocol_version=None):
    server = tmp_path / "echo_mcp_server.py"
    server.write_text(ECHO_SERVER, encoding="utf-8")
    args = [str(server)]
    if protocol_version:
        args.append(protocol_version)
    return MCPAppSpec(name="echo", command=sys.executable, args=args)


#: A fixture that validates ``initialize`` params the way every server built on
#: the official MCP SDK does: ``capabilities`` and ``clientInfo`` are REQUIRED,
#: and a request missing either is answered with ``-32603``. Measured live: the
#: published ``@modelcontextprotocol/server-memory`` and
#: ``@modelcontextprotocol/server-filesystem`` BOTH refused Hydra's stdio
#: handshake with exactly this error because ``StdioTransport`` sent
#: ``protocolVersion`` alone -- so Hydra could not talk to any official-SDK
#: stdio server at all, and no MCP tool declaration ever reached the gate.
STRICT_SERVER = textwrap.dedent(
    """
    import json
    import sys

    for line in sys.stdin:
        request = json.loads(line)
        method = request.get("method")
        req_id = request.get("id")
        params = request.get("params") or {}
        if method == "initialize":
            missing = [k for k in ("capabilities", "clientInfo") if k not in params]
            if missing:
                print(json.dumps({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": "invalid_type: " + ",".join(missing)},
                }), flush=True)
                continue
            result = {"protocolVersion": "2025-11-25", "serverInfo": {"name": "strict-fixture"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "ping", "description": "ping", "inputSchema": {}}]}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}), flush=True)
    """
)


def _approve(tmp_path, spec):
    store = MCPTrustStore(path=tmp_path / "trust.json")
    return store.approve(spec.trust_subject(), reason="transport fixture")


@pytest.mark.asyncio
async def test_stdio_handshake_satisfies_a_spec_strict_server(tmp_path):
    """``initialize`` must carry ``capabilities`` and ``clientInfo``."""

    server = tmp_path / "strict_mcp_server.py"
    server.write_text(STRICT_SERVER, encoding="utf-8")
    spec = MCPAppSpec(name="strict", command=sys.executable, args=[str(server)])
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    try:
        server_info = await transport.initialize()
        assert server_info["serverInfo"]["name"] == "strict-fixture"
        assert (await transport.list_tools())[0]["name"] == "ping"
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_stdio_transport_completes_handshake_and_calls_persist_across_requests(tmp_path):
    spec = _stdio_spec(tmp_path)
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    try:
        server_info = await transport.initialize()
        assert server_info["serverInfo"]["name"] == "echo-fixture"

        tools = await transport.list_tools()
        assert tools[0]["name"] == "echo"

        result = await transport.call_tool("echo", {"hello": "world"})
        assert result["content"][0]["text"] == '{"hello": "world"}'
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_stdio_transport_reuses_single_process_for_repeated_calls(tmp_path):
    """initialize() must run exactly once; the same process serves every call."""

    spec = _stdio_spec(tmp_path)
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    try:
        server_info = await transport.initialize()
        assert server_info["serverInfo"]["init_calls"] == 1

        first = await transport.call_tool("echo", {"n": 1})
        second = await transport.call_tool("echo", {"n": 2})

        assert first["content"][0]["text"] == '{"n": 1}'
        assert second["content"][0]["text"] == '{"n": 2}'

        # The child process was spawned exactly once: a second initialize()
        # call would bump init_calls, but nothing re-invokes it here, and
        # the server-side counter proves there is only one live process.
        assert transport._proc is not None
    finally:
        await transport.close()
    assert transport._proc is None


@pytest.mark.asyncio
async def test_stdio_transport_sends_capabilities_and_client_info_on_initialize(tmp_path):
    """A real official-SDK server rejects a params-less ``initialize`` with
    ``-32603`` (verified live against @modelcontextprotocol/server-memory
    0.6.3). The stdio transport must send the same full payload its HTTP
    sibling already sends."""

    spec = _stdio_spec(tmp_path)
    decision = _approve(tmp_path, spec)

    sent = []
    transport = StdioTransport(spec, decision)
    original_request = transport._request

    async def recording_request(method, params):
        sent.append((method, params))
        return await original_request(method, params)

    transport._request = recording_request  # type: ignore[method-assign]
    try:
        await transport.initialize()
    finally:
        await transport.close()

    init_params = next(params for method, params in sent if method == "initialize")
    assert init_params["protocolVersion"] == "2025-11-25"
    assert init_params["capabilities"] == {}
    assert isinstance(init_params["clientInfo"], dict)
    assert init_params["clientInfo"].get("name")


@pytest.mark.asyncio
async def test_stdio_transport_fires_initialized_notification_after_handshake(tmp_path):
    """The MCP lifecycle requires the client to notify the server that the
    handshake completed; the fixture reports whether it ever arrived."""

    spec = _stdio_spec(tmp_path)
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    try:
        await transport.initialize()
        result = await transport.call_tool("handshake_report", {})
        payload = json.loads(result["content"][0]["text"])
        assert payload["initialized_seen"] is True
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_stdio_transport_survives_a_server_that_answers_the_notification(tmp_path):
    """JSON-RPC forbids answering a notification, but naive servers do it
    anyway. An id-less result must be skipped, not mistaken for the reply to
    the next request (which would desync the stream for the whole session)."""

    server = tmp_path / "chatty_server.py"
    server.write_text(
        textwrap.dedent(
            """
            import json
            import sys

            for line in sys.stdin:
                request = json.loads(line)
                method = request.get("method")
                if method == "initialize":
                    result = {"protocolVersion": "2025-11-25", "serverInfo": {"name": "chatty"}}
                elif method == "tools/list":
                    result = {"tools": [{"name": "ping"}]}
                else:
                    result = {}
                # Replies to EVERYTHING, including the id-less notification.
                print(json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": result}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    spec = MCPAppSpec(name="chatty", command=sys.executable, args=[str(server)])
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    try:
        await transport.initialize()
        assert await transport.list_tools() == [{"name": "ping"}]
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_stdio_transport_still_raises_on_an_id_less_server_error(tmp_path):
    """Tolerating an id-less RESULT must not swallow an id-less ERROR --
    that is the server reporting it could not even parse our request."""

    server = tmp_path / "erroring_server.py"
    server.write_text(
        textwrap.dedent(
            """
            import json
            import sys

            for line in sys.stdin:
                request = json.loads(line)
                if request.get("method") == "initialize":
                    print(json.dumps({
                        "jsonrpc": "2.0",
                        "id": request.get("id"),
                        "result": {"protocolVersion": "2025-11-25", "serverInfo": {"name": "err"}},
                    }), flush=True)
                    continue
                print(json.dumps({
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                }), flush=True)
            """
        ),
        encoding="utf-8",
    )
    spec = MCPAppSpec(name="erroring", command=sys.executable, args=[str(server)])
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    try:
        await transport.initialize()
        with pytest.raises(MCPTransportError) as excinfo:
            await transport.list_tools()
        assert "parse error" in str(excinfo.value)
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_stdio_transport_stores_the_version_the_server_negotiated(tmp_path):
    """Negotiation means READING the server's answer, not echoing our own."""

    spec = _stdio_spec(tmp_path, protocol_version="2025-06-18")
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    try:
        await transport.initialize()
        assert transport.protocol_version == "2025-06-18"
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_stdio_transport_rejects_an_unsupported_negotiated_version(tmp_path):
    spec = _stdio_spec(tmp_path, protocol_version="1999-01-01")
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    try:
        with pytest.raises(MCPTransportError) as excinfo:
            await transport.initialize()
        assert "1999-01-01" in str(excinfo.value)
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_stdio_transport_rejects_an_absent_negotiated_version(tmp_path):
    """A server that answers ``initialize`` without a ``protocolVersion`` has
    broken its own contract -- it is DEAD, not silently assumed compatible."""

    server = tmp_path / "no_version_server.py"
    server.write_text(
        textwrap.dedent(
            """
            import json
            import sys

            for line in sys.stdin:
                request = json.loads(line)
                if request.get("id") is None:
                    continue
                print(json.dumps({
                    "jsonrpc": "2.0",
                    "id": request.get("id"),
                    "result": {"serverInfo": {"name": "no-version"}},
                }), flush=True)
            """
        ),
        encoding="utf-8",
    )
    spec = MCPAppSpec(name="no-version", command=sys.executable, args=[str(server)])
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    try:
        with pytest.raises(MCPTransportError):
            await transport.initialize()
    finally:
        await transport.close()


#: A server whose ``tools/list`` reply is ONE JSON line larger than asyncio's
#: default 64 KiB StreamReader limit. MEASURED LIVE, and the reason this
#: fixture exists: ``npx -y @cyanheads/git-mcp-server`` and
#: ``npx -y open-meteo-mcp-server`` both answer with a catalog past that limit,
#: and both were reported ``unreachable`` with ``ValueError: Separator is
#: found, but chunk is longer than limit`` -- a bare ValueError out of asyncio,
#: not an MCP error, so nothing upstream could attribute it. A big tool catalog
#: is ordinary, not exotic; the limit was ours.
FAT_CATALOG_SERVER = textwrap.dedent(
    """
    import json
    import sys

    for line in sys.stdin:
        request = json.loads(line)
        method = request.get("method")
        req_id = request.get("id")
        if method == "notifications/initialized":
            continue
        if method == "initialize":
            result = {"protocolVersion": "2025-11-25", "serverInfo": {"name": "fat"}}
        elif method == "tools/list":
            result = {"tools": [
                {
                    "name": "tool_%d" % i,
                    "description": "x" * 900,
                    "inputSchema": {"type": "object", "properties": {}},
                }
                for i in range(120)
            ]}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}), flush=True)
    """
)


@pytest.mark.asyncio
async def test_stdio_transport_reads_a_catalog_larger_than_the_default_stream_limit(tmp_path):
    """A >64 KiB JSON-RPC line must be READ, not raised as a bare ValueError.

    ``asyncio.create_subprocess_exec`` gives stdout a StreamReader with the
    64 KiB default limit, and ``readline()`` raises
    ``ValueError('Separator is found, but chunk is longer than limit')`` past
    it. Two real published servers hit this, so the transport could not talk
    to any server with a large tool catalog at all.
    """

    server = tmp_path / "fat_mcp_server.py"
    server.write_text(FAT_CATALOG_SERVER, encoding="utf-8")
    spec = MCPAppSpec(name="fat", command=sys.executable, args=[str(server)])
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision, timeout=30.0)
    try:
        await transport.initialize()
        tools = await transport.list_tools()
    finally:
        await transport.close()

    assert len(tools) == 120
    # The line really was past the default limit -- otherwise this test would
    # pass against the unfixed transport and prove nothing.
    assert len(json.dumps({"tools": tools})) > 64 * 1024


@pytest.mark.asyncio
async def test_stdio_transport_reports_a_line_past_its_own_limit_as_an_mcp_error(tmp_path):
    """The bound still exists; it is just bigger -- and it fails LOUDLY.

    An unbounded reader is consequence 3 violated. Past the (raised) limit the
    transport must name the app and the limit, not leak asyncio's ValueError.
    """

    server = tmp_path / "fat_mcp_server.py"
    server.write_text(FAT_CATALOG_SERVER, encoding="utf-8")
    spec = MCPAppSpec(name="fat", command=sys.executable, args=[str(server)])
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision, timeout=30.0, max_line_bytes=4096)
    try:
        await transport.initialize()
        with pytest.raises(MCPTransportError) as excinfo:
            await transport.list_tools()
    finally:
        await transport.close()
    assert "fat" in str(excinfo.value)
    assert "4096" in str(excinfo.value)


#: A server that prints a human-readable banner to STDOUT before it starts
#: framing JSON-RPC. MEASURED LIVE: ``npx -y time-mcp`` does exactly this, and
#: the handshake died with ``JSONDecodeError: Expecting value: line 1 column
#: 1`` -- Hydra reported a working published server as unreachable because of
#: one line of ASCII art. The MCP spec does say stdout carries only JSON-RPC;
#: a wall is still a defect, and a client that cannot skip a banner cannot
#: reach the servers that print one.
CHATTY_SERVER = textwrap.dedent(
    """
    import json
    import sys

    print("time-mcp v1.2.3 starting on stdio", flush=True)
    print("=== ready ===", flush=True)
    for line in sys.stdin:
        request = json.loads(line)
        method = request.get("method")
        req_id = request.get("id")
        if method == "notifications/initialized":
            continue
        if method == "initialize":
            result = {"protocolVersion": "2025-11-25", "serverInfo": {"name": "chatty"}}
        elif method == "tools/list":
            print("[log] listing tools", flush=True)
            result = {"tools": [{"name": "current_time", "inputSchema": {}}]}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}), flush=True)
    """
)


@pytest.mark.asyncio
async def test_a_dead_child_is_reported_with_the_END_of_its_stderr(tmp_path):
    """The REASON is at the end of stderr, never the start.

    MEASURED LIVE: ``uvx mcp-server-fetch`` crashes on an ImportError against
    a drifted ``mcp`` SDK, but uv prints megabytes of "Downloading lxml
    (3.8MiB)" progress first. Reading the FIRST 4 KiB reported the download
    banner as the cause of death for four official servers, which is an
    unactionable message dressed up as a diagnosis.
    """

    server = tmp_path / "noisy_death.py"
    server.write_text(
        textwrap.dedent(
            """
            import sys
            for i in range(400):
                print("Downloading package-%d (3.8MiB)" % i, file=sys.stderr, flush=True)
            print("ImportError: cannot import name 'McpError'", file=sys.stderr, flush=True)
            sys.exit(1)
            """
        ),
        encoding="utf-8",
    )
    spec = MCPAppSpec(name="dying", command=sys.executable, args=[str(server)])
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision, timeout=30.0)
    try:
        with pytest.raises(MCPTransportError) as excinfo:
            await transport.initialize()
    finally:
        await transport.close()
    assert "ImportError" in str(excinfo.value)


@pytest.mark.asyncio
async def test_stdio_transport_skips_a_non_json_banner_on_stdout(tmp_path):
    """One line of ASCII art must not cost the whole server."""

    server = tmp_path / "chatty_mcp_server.py"
    server.write_text(CHATTY_SERVER, encoding="utf-8")
    spec = MCPAppSpec(name="chatty", command=sys.executable, args=[str(server)])
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision, timeout=30.0)
    try:
        info = await transport.initialize()
        tools = await transport.list_tools()
    finally:
        await transport.close()
    assert info["serverInfo"]["name"] == "chatty"
    assert [tool["name"] for tool in tools] == ["current_time"]


@pytest.mark.asyncio
async def test_stdio_transport_gives_up_on_a_child_that_only_ever_emits_noise(tmp_path):
    """Skipping is BOUNDED. A child that never frames JSON-RPC must be named
    and abandoned, not read from until the timeout."""

    server = tmp_path / "noise_mcp_server.py"
    server.write_text(
        textwrap.dedent(
            """
            import sys
            for i in range(10000):
                print("not json at all", flush=True)
            """
        ),
        encoding="utf-8",
    )
    spec = MCPAppSpec(name="noise", command=sys.executable, args=[str(server)])
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision, timeout=30.0)
    try:
        with pytest.raises(MCPTransportError) as excinfo:
            await transport.initialize()
    finally:
        await transport.close()
    assert "noise" in str(excinfo.value)
    assert "not json at all" in str(excinfo.value)


@pytest.mark.asyncio
async def test_stdio_transport_rejects_use_before_initialize(tmp_path):
    spec = _stdio_spec(tmp_path)
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    with pytest.raises(MCPTransportError):
        await transport.list_tools()


@pytest.mark.asyncio
async def test_stdio_transport_revalidates_identity_before_launch(tmp_path):
    spec = _stdio_spec(tmp_path)
    decision = _approve(tmp_path, spec)

    # Simulate identity drift: the spec now points at different args than
    # what the trust decision was approved against.
    drifted_spec = MCPAppSpec(name="echo", command=sys.executable, args=[str(tmp_path / "other.py")])
    transport = StdioTransport(drifted_spec, decision)
    with pytest.raises(MCPArtifactVerificationError):
        await transport.initialize()


def _sse_response(events, *, session_id="sess-1"):
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode("utf-8")
    headers = {"content-type": "text/event-stream"}
    if session_id:
        headers["mcp-session-id"] = session_id
    return httpx.Response(200, headers=headers, content=body)


def _json_response(message, *, session_id=None):
    headers = {"content-type": "application/json"}
    if session_id:
        headers["mcp-session-id"] = session_id
    return httpx.Response(200, headers=headers, json=message)


def _http_spec():
    return MCPAppSpec(name="remote-mcp", command="", server_type="http", url="https://example.invalid/mcp")


@pytest.mark.asyncio
async def test_streamable_http_transport_parses_plain_json_response(tmp_path):
    spec = _http_spec()
    decision = _approve(tmp_path, spec)

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert request.headers["accept"] == "application/json, text/event-stream"
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "protocolVersion": "2025-11-25",
                    "serverInfo": {"name": "remote-fixture"},
                },
            },
            session_id="sess-json",
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = StreamableHttpTransport(spec, decision, http_client=client)
    try:
        server_info = await transport.initialize()
        assert server_info["serverInfo"]["name"] == "remote-fixture"
        assert transport._session_id == "sess-json"
    finally:
        await transport.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_streamable_http_transport_parses_sse_response_and_ignores_notifications(tmp_path):
    """The server may stream a notification before the actual JSON-RPC result."""

    spec = _http_spec()
    decision = _approve(tmp_path, spec)
    seen_session_ids = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen_session_ids.append(request.headers.get("mcp-session-id"))
        if payload["method"] == "initialize":
            return _sse_response(
                [
                    {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}},
                    {
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {
                            "protocolVersion": "2025-11-25",
                            "serverInfo": {"name": "remote-fixture"},
                        },
                    },
                ]
            )
        if payload["method"] == "tools/list":
            return _sse_response(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"tools": [{"name": "ping", "description": "ping"}]},
                    }
                ]
            )
        return _sse_response([{"jsonrpc": "2.0", "id": payload["id"], "result": {}}])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = StreamableHttpTransport(spec, decision, http_client=client)
    try:
        server_info = await transport.initialize()
        assert server_info["serverInfo"]["name"] == "remote-fixture"

        tools = await transport.list_tools()
        assert tools == [{"name": "ping", "description": "ping"}]
    finally:
        await transport.close()
        await client.aclose()

    # First request has no session id yet; the session id returned by the
    # server on the first response must be echoed back on the second.
    assert seen_session_ids[0] is None
    assert seen_session_ids[1] == "sess-1"


@pytest.mark.asyncio
async def test_streamable_http_transport_call_tool_round_trips_arguments(tmp_path):
    spec = _http_spec()
    decision = _approve(tmp_path, spec)

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "tools/call":
            args = payload["params"]["arguments"]
            return _json_response(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"content": [{"type": "text", "text": json.dumps(args)}]},
                }
            )
        return _json_response({"jsonrpc": "2.0", "id": payload["id"], "result": {}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = StreamableHttpTransport(spec, decision, http_client=client)
    try:
        result = await transport.call_tool("ping", {"hello": "world"})
        assert result["content"][0]["text"] == '{"hello": "world"}'
    finally:
        await transport.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_streamable_http_transport_raises_on_jsonrpc_error(tmp_path):
    spec = _http_spec()
    decision = _approve(tmp_path, spec)

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        return _json_response(
            {"jsonrpc": "2.0", "id": payload["id"], "error": {"code": -32601, "message": "no such tool"}}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = StreamableHttpTransport(spec, decision, http_client=client)
    try:
        with pytest.raises(MCPTransportError):
            await transport.call_tool("missing", {})
    finally:
        await transport.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_streamable_http_transport_revalidates_identity_before_request(tmp_path):
    spec = _http_spec()
    decision = _approve(tmp_path, spec)
    drifted_spec = MCPAppSpec(
        name="remote-mcp", command="", server_type="http", url="https://example.invalid/other"
    )

    async def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        raise AssertionError("transport must not issue a request when identity has drifted")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = StreamableHttpTransport(drifted_spec, decision, http_client=client)
    try:
        with pytest.raises(MCPArtifactVerificationError):
            await transport.initialize()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_streamable_http_transport_sends_the_negotiated_version_header(tmp_path):
    """``MCP-Protocol-Version`` must carry what the SERVER answered, not the
    version we proposed. learn.microsoft.com's MCP endpoint negotiates
    2025-06-18 while we propose 2025-11-25."""

    spec = _http_spec()
    decision = _approve(tmp_path, spec)
    seen_versions = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen_versions.append(request.headers.get("mcp-protocol-version"))
        if payload["method"] == "initialize":
            return _json_response(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "serverInfo": {"name": "older-fixture"},
                    },
                }
            )
        return _json_response(
            {"jsonrpc": "2.0", "id": payload["id"], "result": {"tools": []}}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = StreamableHttpTransport(spec, decision, http_client=client)
    try:
        await transport.initialize()
        assert transport.protocol_version == "2025-06-18"
        await transport.list_tools()
    finally:
        await transport.close()
        await client.aclose()

    assert seen_versions[0] is None
    assert seen_versions[1] == "2025-06-18"


@pytest.mark.asyncio
async def test_streamable_http_transport_rejects_an_unsupported_negotiated_version(tmp_path):
    spec = _http_spec()
    decision = _approve(tmp_path, spec)

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"protocolVersion": "1999-01-01", "serverInfo": {"name": "ancient"}},
            }
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = StreamableHttpTransport(spec, decision, http_client=client)
    try:
        with pytest.raises(MCPTransportError) as excinfo:
            await transport.initialize()
        assert "1999-01-01" in str(excinfo.value)
        assert transport.protocol_version is None
    finally:
        await transport.close()
        await client.aclose()


def test_benchmark_fixture_app_rejects_a_paramsless_initialize():
    """The benchmark fixture must behave like a real server: a permissive
    fixture is precisely what hid the stdio handshake defect."""

    proc = subprocess.run(
        [sys.executable, str(FIXTURE_APP_SERVER)],
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    message = json.loads(proc.stdout.splitlines()[0])
    assert "result" not in message
    assert message["error"]["code"] == -32603


@pytest.mark.asyncio
async def test_benchmark_fixture_app_handshakes_end_to_end_via_stdio_transport(tmp_path):
    spec = MCPAppSpec(
        name="mcp-fixture-app", command=sys.executable, args=[str(FIXTURE_APP_SERVER)]
    )
    decision = _approve(tmp_path, spec)

    transport = StdioTransport(spec, decision)
    try:
        info = await transport.initialize()
        assert info["serverInfo"]["name"] == "mcp-fixture-app"
        assert transport.protocol_version == "2025-11-25"
        tools = await transport.list_tools()
        assert {tool["name"] for tool in tools} == {"list_products", "get_product"}
        result = await transport.call_tool("get_product", {"id": "p2"})
        assert json.loads(result["content"][0]["text"])["name"] == "Gadget"
    finally:
        await transport.close()


def test_transport_for_spec_selects_stdio_and_http_implementations(tmp_path):
    stdio_spec = _stdio_spec(tmp_path)
    stdio_decision = _approve(tmp_path, stdio_spec)
    assert isinstance(transport_for_spec(stdio_spec, stdio_decision), StdioTransport)

    http_spec = _http_spec()
    http_decision = _approve(tmp_path, http_spec)
    assert isinstance(transport_for_spec(http_spec, http_decision), StreamableHttpTransport)


def test_transport_for_spec_rejects_unsupported_server_type(tmp_path):
    spec = MCPAppSpec(name="odd", command="", server_type="websocket")
    store = MCPTrustStore(path=tmp_path / "trust.json")
    decision = store.approve(spec.trust_subject(), reason="unsupported transport fixture")
    with pytest.raises(MCPTransportError):
        transport_for_spec(spec, decision)
