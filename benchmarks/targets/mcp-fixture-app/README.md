# mcp-fixture-app

A minimal, dependency-free, real stdio MCP server fixture used by the
`goal-only-100` corpus's `mcp` category (see
`benchmarks/corpora/sites.json`'s `mcp-fixture-app` entry).

Run it directly:

```
python benchmarks/targets/mcp-fixture-app/server.py
```

It speaks newline-delimited JSON-RPC 2.0 over stdin/stdout, matching
`hydra_aci.mcp_client.transports.StdioTransport`'s framing exactly:
`initialize`, `tools/list`, `tools/call`. Tools: `list_products()` (returns a
fixed 3-item product list) and `get_product(id)` (returns one product record
or an `isError` result for an unknown id).

It VALIDATES `initialize` params the way a real official-SDK server does: an
`initialize` without `protocolVersion`, `capabilities` and `clientInfo` is
answered with JSON-RPC `-32603`, and JSON-RPC notifications (no `id`, e.g.
the client's `notifications/initialized`) get no response. This is not
decoration — while this fixture accepted anything, it certified a Hydra stdio
handshake that every real MCP server rejected.

This is a genuine fixture server, not a hand-authored bypass tool: a test
that mounts it via Hydra's real `MCPAppBridge`/`mount()` path exercises the
actual auto-discovery flow (`tools/list` is fetched, not hardcoded), which is
exactly what `MCPAutoDiscoveryVerifier`-style checks in
`benchmarks/harness/verifiers.py` need to find real evidence for.

`[TODO]`: `benchmarks/targets/docker-compose.yml`'s `mcp-fixture-app` service
block is a placeholder image only for CI-build-context completeness — this
fixture is a stdio subprocess, not an HTTP service, and Hydra mounts it by
spawning `python benchmarks/targets/mcp-fixture-app/server.py` directly (see
`hydra_aci.mcp_app_bridge.MCPAppSpec`), never through the Docker container.
