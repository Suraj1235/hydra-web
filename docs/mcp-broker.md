# MCP Broker: Persistent Pool, Streamable-HTTP/SSE, Trust

Hydra can import, compile, and call *existing* upstream MCP servers as
capabilities rather than reimplementing every integration. This page covers
the three layers that make that safe and non-wasteful:
`hydra_aci/mcp_app_bridge.py` (specs + trust wiring), `hydra_aci/trust.py`
(artifact-bound trust decisions), and `hydra_aci/mcp_client/` (the
persistent connection pool and wire transports).

## Killing process-per-call

Before this layer, every `list_tools()` and every `call_tool()` on
`MCPAppClient` spawned a fresh subprocess and re-ran the MCP `initialize`
handshake from scratch (`mcp_client/pool.py:1-14`, describing the prior
`MCPAppClient._process` / `_MCPProcessContext` behavior). `ConnectionPool`
(`hydra_aci/mcp_client/pool.py:111-213`) replaces that with one supervised,
long-lived `Transport` per `(trust identity, auth scope)` key, reused across
`initialize` and every subsequent `list_tools`/`call_tool`:

- `ConnectionPool.get(spec, decision, auth_scope=...)`
  (`pool.py:137-181`) recomputes the live trust identity, then either
  returns the existing healthy connection for that key unchanged (no new
  process, no repeated handshake) or connects a fresh transport, calls
  `initialize()` on it exactly once, and files it.
- A connection found dead (`is_healthy()` false — process exited, socket
  closed) is retired and replaced by a fresh connect, never silently reused
  or resurrected in place (`pool.py:171-181`, `_retire` at `pool.py:183-191`).
- `close_all()` closes every pooled transport (killing stdio child processes,
  closing HTTP/SSE sessions) even if individual closes raise, and marks each
  connection retired so a caller still holding a reference observes
  `is_healthy() is False` afterward (`pool.py:193-210`).

`MCPAppBridge.aclose()` (`mcp_app_bridge.py:281-284`) delegates straight to
`self._pool.close_all()`, so the bridge itself never has to know about
individual transports' lifecycles.

## Wire transports

`hydra_aci/mcp_client/transports.py` defines the `Transport` protocol
(`initialize`, `list_tools`, `call_tool`, `close`) and two implementations,
selected by `transport_for_spec` (`transports.py:373-388`):

- **`StdioTransport`** (`transports.py:101-226`) — wraps one long-lived
  child process using the same newline-delimited JSON-RPC framing
  `MCPAppClient._request` already spoke, except the process is spawned
  exactly once in `initialize()` and reused by every subsequent call instead
  of per-call.
- **`StreamableHttpTransport`** (`transports.py:229-370`) — net-new: issues
  JSON-RPC requests as HTTP POSTs against `spec.url`. Per the MCP Streamable
  HTTP transport spec, the server may reply with a single JSON document or a
  `text/event-stream` (SSE) stream carrying the eventual JSON-RPC response
  (matched by `id`) plus any server-initiated notifications along the way
  (`_read_sse_response`, `transports.py:337-360`). It honors an
  `Mcp-Session-Id` response header by echoing it back on subsequent requests
  and sends an `MCP-Protocol-Version` header once `initialize` has run.

### The handshake both transports share

`initialize` is one payload for both wires, built by `_initialize_params()`:
`protocolVersion` **plus** `capabilities` and `clientInfo`. Servers built on
the official MCP SDK reject an `initialize` whose params omit either with
JSON-RPC `-32603` (verified live against
`@modelcontextprotocol/server-memory`), so a transport that sends
`protocolVersion` alone cannot talk to a real server at all. `StdioTransport`
then fires the `notifications/initialized` lifecycle notification, the same
one the HTTP MCP caller in `hydra_aci/action_executor.py` already sends.

Negotiation means *reading the server's answer*: both transports store the
`protocolVersion` the server returned (each transport's `protocol_version`)
and send that value — not the one we proposed — in the
`MCP-Protocol-Version` header.
`_negotiated_protocol_version` rejects a missing version, or one outside
`_SUPPORTED_PROTOCOL_VERSIONS` (`2024-11-05`, `2025-03-26`, `2025-06-18`,
`2025-11-25`), with `MCPTransportError`: an unintelligible server is DEAD,
never silently assumed compatible.

Both transports call `_revalidate_identity` (`transports.py:85-98`)
immediately before doing anything that talks to the outside world — launching
a process, or issuing an HTTP request — mirroring the pre-launch check that
already existed in `mcp_app_bridge._MCPProcessContext.__aenter__`. The pool
re-validates again on every checkout (belt-and-suspenders, not
either/or).

## Trust: artifact-bound identity, not a name string

`hydra_aci/trust.py` defines `MCPTrustSubject` (`trust.py:136-227`), a
normalized identity computed from the *exact* launch artifact: resolved
command path, executable SHA-256, any declared checksum (verified against
the SHA-256 at creation time), a mutable-package-selector check (rejects
bare `npx foo` without an exact pinned version — `_package_selector`,
`trust.py:80-94`, `_is_exact_package_selector`, `trust.py:102-107`), argument
file hashes, normalized URL, and requested env keys. All of that is hashed
into one `identity_id` (`trust.py:209-225`). `MCPTrustDecision`
(`trust.py:229-235`) pairs an approval against one such subject, plus which
of the subject's *requested* env keys were actually approved.

Two invariants follow directly from this design:

- **Identity, not name, keys everything.** `ConnectionPool.key_for` uses
  `decision.subject.identity_id`, never the app's display name
  (`pool.py:131-135`) — if the underlying artifact changes (different
  binary, different pinned version, different checksum), that is a
  *different* key. A stale process can never silently serve a call under a
  new identity.
- **Re-validated at connect and at every checkout, not only at approval
  time.** `ConnectionPool.get` recomputes `spec.trust_subject().identity_id`
  and compares it to `decision.subject.identity_id` before touching the pool
  at all (`pool.py:162-166`); `_revalidate_identity` does the same again
  inside the transport at launch/request time. Any drift raises
  `MCPArtifactVerificationError` / `MCPPoolTrustError` — fail closed, no
  silent fallback to the new artifact.

`MCPTrustStore` (`trust.py:238-352`) persists approved decisions to a
platform-local state path (never inside a mounted project —
`default_trust_store_path`, `trust.py:21-28`), with the file and its parent
directory chmod'd to owner-only (`0600`/`0700`, `trust.py:279-297`).
`approve()` (`trust.py:299-326`) refuses to approve any env key the subject
did not itself request, and requires a non-empty human `reason` for the
approval to be persisted.

## Environment allowlisting

`build_child_environment(spec, decision)` (`mcp_app_bridge.py:235-246`)
builds every child process's/session's environment from exactly two
sources: OS environment keys on a small safe allowlist (`_SAFE_OS_ENV_KEYS`
— things like `PATH`, `TEMP`, `SYSTEMROOT`), plus the app's own declared env
vars, but *only* the subset the trust decision actually approved
(`decision.approved_env_keys`). It is never `os.environ.copy()`, at initial
connect or on any later reconnect — both `StdioTransport._launch` and
`ConnectionPool` route through this same function.

## Honest current-state and limitations

- `_SUPPORTED_SERVER_TYPES` (`mcp_app_bridge.py:255`) covers `stdio`,
  `http`, `streamable-http`, and `sse`. A transport is only ever selected
  for an already trust-approved identity — widening this set widens *what
  kind of connection* an approved app may use, not *what runs without
  approval*.
- The exact-pinned-version rule for package-selector launchers (`npx`,
  `uvx`, `bunx`, `pipx`, `pnpm dlx`) means a mutable/unpinned selector is
  refused outright for persistent trust (`MCPArtifactVerificationError`) —
  by design, not yet a configurable policy.
- `MCPTrustStore` is a local, single-machine trust store; it does not today
  implement fleet-wide or remote trust distribution.
