# Hydra Public API Reference

This document covers the public surface of the Hydra SDK, the module-level convenience function, the MCP server usage, and the framework adapter entry points. It is derived from the source of `hydra_aci/sdk.py` and the adapter modules; method signatures are authoritative as of the current HEAD.

---

## HydraSDK

```python
from hydra_aci.sdk import HydraSDK
```

`HydraSDK` is the primary entry point for programmatic use. It manages the orchestration kernel, all eight Head instances, and the browser enclave lifecycle.

### Constructor

```python
HydraSDK(config: Optional[HydraConfig] = None)
```

Creates an SDK instance. If `config` is omitted, `HydraConfig()` is used with all defaults.

When an asyncio event loop is already running at construction time, the background session-cleanup task is started immediately. Otherwise, call `await sdk.start()` or use the SDK as an async context manager.

**Async context manager usage (recommended):**

```python
async with HydraSDK() as sdk:
    result = await sdk.execute(...)
```

---

### Core Methods

#### `compile`

```python
async def compile(
    target: str,
    goal: Optional[str] = None,
    credentials: Optional[Dict[str, str]] = None,
    mode: str = "stealth",
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
    browserbase_project_id: Optional[str] = None,
) -> Dict[str, Any]
```

Runs a non-executing discovery pass and returns Hydra's canonical web
capability catalog. It may launch a browser when required for discovery, but it
does not call any generated tool and closes the temporary session before
returning.

Returns `status="compiled"`, raw `tools`, canonical `capabilities`, a
structured-first `route_plan`, `browser_launched`, and redaction-safe
`execution_context`.

The capability catalog is a compile-stage artifact. H1 emits native
capabilities for structured discovery, H2 emits native capabilities for initial
AXTree-derived form/link/download surfaces, H3 contributes observed-XHR tools
with H3 provenance, and H4 emits the descriptor-derived catalog for the full JIT
tool set. The SDK merges those catalogs, dedupes by stable identity, and stores
only the resulting canonical IR on the session-facing surface.

#### `mount`

```python
async def mount(
    target: str,
    goal: Optional[str] = None,
    credentials: Optional[Dict[str, str]] = None,
    probe: str = "auto",
    mode: str = "stealth",
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
    browserbase_project_id: Optional[str] = None,
) -> Dict[str, Any]
```

Opens a persistent Hydra web capability workspace. This is the SDK equivalent
of MCP `hydra_mount`: it returns `session_id`, raw `tools`, canonical
`capabilities`, a `route_plan`, MCP-style resource names, `browser_launched`,
and `execution_context`. Call `close_session(session_id)` when done.

Each capability has a stable `id`, namespaced `name`, original `tool_name`,
`input_schema`, optional `output_schema`, `source_type`, `auth_required`,
`side_effect`, `confidence`, `verifier`, `fallback_chain`, and
`redaction_policy`. This is the canonical IR consumed by harness-facing
adapters.

Mounted sessions preserve the same merged catalog used by `compile()`: native
H1/H2 head output plus H4 descriptor-derived capabilities after H3 network tools
are merged. The SDK keeps a `capability_index` so callers can execute by
canonical id, namespaced name, or original tool name without re-inferring tool
semantics at the transport edge.

`probe` controls the browser-as-probe decision layer:

- `"auto"` records a probe decision when the catalog is thin or lacks a direct
  structured route.
- `"always"` records a probe decision unconditionally.
- `"off"` mounts without calling the probe orchestrator.

When a probe decision is recorded, the result includes `probe_result` and
`replay_trace_id`. The trace is redaction-safe: targets are represented by hash
and length, not raw query strings.

#### `probe`

```python
async def probe(
    target: str,
    goal: Optional[str] = None,
    credentials: Optional[Dict[str, str]] = None,
    mode: str = "stealth",
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
    browserbase_project_id: Optional[str] = None,
) -> Dict[str, Any]
```

Opens a persistent Hydra web capability workspace like `mount`, but presents
the result as a browser-as-probe pass. Hydra may launch a governed browser
session to discover cookies, app state, form structure, XHR/fetch calls, and
route transitions, then separates the resulting catalog into direct
machine-usable capabilities and browser-action fallbacks. It does not execute a
generated capability.

Returns `status="probed"`, the normal mounted-session fields, plus
`direct_capabilities`, `browser_action_capabilities`, and `probe_summary`.
`probe_summary` includes direct and browser-action counts, source-type counts
for direct capabilities, the preferred route's source type and tool name,
whether a browser was launched, and `fallback_reason="no_direct_capability"`
when probing found only browser fallbacks.
The response also includes `probe_result`, which carries the underlying
browser-as-probe decision: stop reason, stable H2 action candidates, observed
endpoint summaries, `should_continue_browser`, and a redaction-safe
`replay_trace_id`.

After classification, the SDK stores this probe memory on the live session and
persists it to H8 with the capability catalog and route plan. Cache-backed
mounts/probes restore the same direct-tool-vs-browser-fallback split when the
profile is reused, preserving stable harness behavior across warm starts.

#### `call_tool`

```python
async def call_tool(
    session_id: str,
    tool_name: str,
    arguments: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]
```

Executes a mounted capability by canonical id, namespaced capability name, or
original JIT tool name. The result includes the resolved `tool_name`,
`requested_tool`, MCP-native tool result, refreshed `capabilities`, refreshed
`route_plan`, and session `execution_context`.

#### `refresh`

```python
async def refresh(session_id: str) -> Dict[str, Any]
```

Re-scouts the mounted target, refreshes JIT tools, rebuilds the canonical
capability catalog, and returns the same catalog/route-plan shape as `mount`.

#### `execute`

```python
async def execute(
    target: str,
    goal: str,
    credentials: Optional[Dict[str, str]] = None,
    mode: str = "stealth",
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
    browserbase_project_id: Optional[str] = None,
) -> Dict[str, Any]
```

Runs the full six-stage pipeline against `target` and returns when the task is complete. The browser session is opened and closed within this call.

**Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `target` | `str` | required | URL or domain to operate on. Scheme is inferred as `https://` if absent. |
| `goal` | `str` | required | Natural-language description of the task to complete. |
| `credentials` | `dict` | `None` | Key/value pairs stored in the Security Vault for browser form injection and API-first auth binding. Keys are matched against DOM field names, exact API auth field names, and common auth aliases such as bearer/access tokens, username/password, and API keys. SDK-loaded credentials are scoped to the active session before use. |
| `mode` | `str` | `"stealth"` | Browser launch mode. `"stealth"` applies BiometricCamouflage. |
| `cdp_url` | `str` | `None` | Connect to an existing browser over the Chrome DevTools Protocol instead of launching a new one. |
| `browserbase_api_key` | `str` | `None` | API key for Browserbase cloud browser sessions. |
| `browserbase_project_id` | `str` | `None` | Browserbase project ID. Required when using `browserbase_api_key`. |

**Returns:** `Dict[str, Any]` with the following keys:

| Key | Type | Description |
|-----|------|-------------|
| `session_id` | `str` | UUID of the session. |
| `status` | `str` | `"completed"`, `"completed (api-first)"`, or `"completed (cache hit)"`. |
| `tools_generated` | `int` | Number of JIT tools synthesized for the page. |
| `tools` | `list` | Present on cache-hit and API-first responses; the cached or structured tool list. |
| `trace` | `list` | Execution trace entries (empty on cache hit). Each entry contains `tool`, `action`, `args`, `result`, `status`; sensitive fields are redacted before return. |
| `cache_hit` | `bool` | `True` only when the response was served from the Knowledge Archive cache. |
| `api_first` | `bool` | Present and `True` when the goal was satisfied through a discovered API, MCP, or embedded app-data tool without launching a browser. |
| `browser_launched` | `bool` | `False` for cache-hit/API-first routes and `True` for browser-control fallback routes. |
| `execution_context` | `dict` | Route and head checkpoint metadata for SDK results. Includes `state`, `route_selected`, `fallback_reason`, `browser_launched`, `head_checkpoints`, `route_history`, `challenge_events`, and `fingerprint_report`. It intentionally omits the raw goal and target so secret-like objective text is not echoed into metadata. |

Trace redaction is applied to both `execute()` and `run()` responses, and to
Head 8 replay archive writes. Fields keyed like `authorization`, `cookie`,
`token`, `secret`, `password`, `api_key`, `apikey`, `x-api-key`, or `vault_key`
are replaced with `[REDACTED]`. The executor receives the original in-memory
values; only returned and persisted traces are scrubbed. H1-generated OpenAPI
auth parameters also carry `meta.sensitive_params`, so SDK traces redact
declared secret arguments even when the external parameter name is generic, such
as an API-key cookie named `session`. H8 stores actual
execution success separately from replay eligibility: successful traces that
contain redacted values are retained as audit records but marked
`replay_safe=false`, so `has_replay()` and `get_replay_plan()` ignore them.
H6 secrets may also carry redaction-safe domain, path, tool, session, and expiry
metadata; scoped secrets fail closed when read outside their allowed scope, and
expired secrets are blocked before decryption.
Trace rows also store `verification_status`: `passed`, `failed`, `unverified`,
or `not_required`. A failed or required-but-missing verifier marks the trace
non-replayable even when the actions succeeded. The SDK includes a conservative
deterministic `TraceVerifier` that can pass traces with inspectable output
evidence, such as non-empty extracted content, static-data path/query results,
successful API status codes, MCP response content, semantic extraction hits, or
visual marker maps. Browser action traces with captured `post_action_evidence`
showing a real URL change, a bounded visible-text hash change, or an explicit
tool postcondition can also pass; the visible text itself is not stored, only
hashes and lengths. Postconditions are opt-in tool metadata and currently cover
selector existence/absence, value/text checks, checked-state checks,
expanded-state checks, and hashed URL checks evaluated after a browser action.
Returned evidence stores
selector hashes/lengths, value/text lengths, and URL hashes/lengths, not raw selector strings,
raw typed values, or raw expected URLs. Pure
action-only traces, such as click/type sequences with no observable result and
no generated or supplied postcondition, remain `unverified` unless an explicit verifier result is
attached. If a legacy replay plan contains a redacted argument, `run()` falls
back to live planning instead of executing the placeholder.
`TraceVerifier.coverage()` returns a redaction-safe JSON report of the evidence
classes covered by the deterministic verifier, including covered heads,
capability sources, operations, uncovered operation classes, and whether the
current coverage meets the S7-G target ratio. It reports the verifier's proof
surface only; it does not read trace contents or claim that every live website
workflow is replayable.

For persisted artifact checks, run:

```bash
python -m hydra_aci.audit.redaction --canary HYDRA_CANARY_SECRET --json \
  logs/ traces/ --archive-db hydra_archive.db
```

The audit scans text artifacts and SQLite archive text columns for the exact
canary. Reports include only a canary SHA-256 hash and leak locations; the raw
canary is never echoed. Exit code `0` means clean, `1` means a leak or scan
error was found, and `2` means invalid CLI arguments.

For structured operational telemetry, use:

```python
from hydra_aci.structured_logging import log_hydra_event

log_hydra_event(
    logger,
    "info",
    head="H3",
    op="observe_xhr",
    session_id=session_id,
    capability_id="example.search",
    outcome="success",
    duration_ms=12.5,
)
```

The emitted JSON record carries the required Hydra event fields in `extra`:
`head`, `op`, `session_id`, optional `capability_id`, `outcome`,
`duration_ms`, and `redacted=true`. The same `session_id` is also promoted to
the top-level formatter field for log aggregators. Empty required strings and
negative durations are rejected, and additional metadata is recursively
redacted by the formatter.
Browser-backed trace rows also store a `trace_fingerprint_hash`. When `run()`
has a fresh compiled page fingerprint, it passes that fingerprint into
`has_replay()` and `get_replay_plan()`, so stale or legacy unfingerprinted traces
are excluded from replay. API-first and other no-browser traces may remain
fingerprintless because there is no live page structure to compare.

When Head 1 finds embedded structured app data in root HTML, `tools`/`trace`
entries may include `static_data_query` actions. These are local no-browser
queries over bounded, redacted payloads such as Next.js `__NEXT_DATA__`, Nuxt
state, Remix context, SvelteKit fetched JSON, Astro island props, Next/React
Flight chunks, Next build manifests, Apollo/Relay caches, tRPC state, route
manifests, or JSON-LD. They support optional `path` and `query` arguments and can
participate in API-first execution for read/extract goals.

Head 1 scout results include `discovery_reports`, a bounded list of structured
explanations for likely machine surfaces that were skipped, invalid, or failed
to fetch. Reports include `source`, `status`, `reason`, and optional `url`,
`path`, `detail`, or `http_status` fields. They do not include response bodies
or schema payloads, so harnesses can expose why Hydra fell back from API/MCP/spec
discovery without leaking target content.

Scout results also include `llms_txt_refs`, the bounded list of actionable
OpenAPI/Swagger/API-docs/MCP/AI-plugin URLs harvested from `/llms.txt` or
`/llms-full.txt`. Those references are fetched through the same advertised
structured-reference path used for root `Link` and HTML spec references, so an
`llms.txt` OpenAPI link can produce normal no-browser `api_call` tools, an
AI-plugin manifest can be followed to its OpenAPI spec, and an HTTP-callable MCP
manifest can produce `api_call` or `mcp_call` tools. Streamable HTTP MCP
manifests preserve their advertised protocol version in `meta.mcp_protocol_version`
for the JSON-RPC handshake. Classic MCP-over-SSE manifests now also produce
`mcp_call` tools: Hydra opens the advertised SSE stream, reads the announced
message endpoint, posts JSON-RPC requests there, and reads `initialize` /
`tools/call` responses from the stream. Stdio and WebSocket-only MCP manifests
are reported with `reason=unsupported_transport` instead of being exposed as
ordinary HTTP API calls.
Head 1 also probes destination-side MCP manifests directly at
`/.well-known/mcp/server.json` and `/.well-known/mcp.json`, so sites with a
machine-readable MCP surface do not need the user to copy an endpoint into
Hydra configuration.

For API-first `api_call` / `mcp_call` execution, Hydra binds only required
arguments it can resolve deterministically from the goal or from caller-supplied
credentials that have first been loaded into H6. Current binding covers
quoted search strings and identifiers, named numeric path/query/body fields,
arrays, enum choices, bearer `Authorization` headers, OpenAPI/Swagger `apiKey`
security schemes in header/query/cookie locations, OpenAPI HTTP bearer/basic
security schemes, Swagger 2 basic auth, OAuth2/OpenID Connect bearer-token
handoff from caller credentials, required nested JSON object bodies,
`allOf`-merged object schemas, and bindable `oneOf` / `anyOf` object branches.
GraphQL per-field tools generated from introspection expose
scalar, array, enum, and input-object arguments through the same schema path.
Safe OpenAPI/Swagger `default` values can satisfy required arguments when the
goal does not provide a value; `example` / `examples` metadata is preserved for
tool UX but is not silently executed as a real argument. H1-generated OpenAPI
tools preserve nested objects, array item schemas, root `allOf` request bodies,
root `oneOf` / `anyOf` polymorphic bodies, and property-level `allOf` / `oneOf`
/ `anyOf` schemas so those shapes can flow through the same binder. Root
polymorphic request bodies appear as a synthetic `body` argument and carry
`meta.body_root_param`; executors unwrap that argument into the actual JSON
payload. For OpenAPI/Swagger auth, H1 selects the first satisfiable security
requirement alternative and exposes supported `apiKey`, HTTP bearer, HTTP basic,
Swagger 2 basic, OAuth2, or OpenID Connect fields as required sensitive
arguments. OAuth2/OpenID Connect support is token handoff: Hydra can use an
existing caller-provided token, but it does not pretend to complete an
interactive consent setup. Basic auth can be supplied as an existing
`Basic ...` header value or as named username/password fields in the goal or
`credentials`; bearer-style auth can be supplied through `authorization`,
`access_token`, `oauth_token`, `id_token`, `bearer_token`, `token`, or
`api_token`, and API-key fields can bind from exact names or common API-key
aliases. Missing or ambiguous required arguments force browser fallback instead
of speculative API calls. When a structured tool is protected only by an
unsupported auth scheme, H1 marks `meta.auth_required=true` and lists
`meta.unsupported_auth_schemes`; the API-first route exits before dispatch with
a fallback reason like `auth required: unsupported ...`.

`execution_context.route_selected` is the SDK's current route decision. Expected
values include `cache_hit`, `api_call`, `mcp_call`, `static_data_query`,
`browser_control`, and `replay_hit`. `route_history` preserves prior route
attempts and fallback reasons, so a caller can distinguish "used browser because
no structured tool matched" from "used browser because a structured call was
missing required arguments" or "used browser because the structured API requires
an auth broker Hydra has not completed yet." Cache fast paths use fallback reason
`cached profile reused without live drift check` and mark
`head_checkpoints.H8.detail` as `drift_unchecked`; live drift validation only
occurs when Hydra has a fresh page fingerprint from a browser compile or
background crawl. This metadata covers `execute()`, `run()`,
`export_dynamic_tools()`, `navigate()`, and lower-level dynamic tool calls
dispatched through MCP or LangChain. Browser action tool calls also update
`head_checkpoints.H5` with enforcement metadata and run H7 challenge checks
before and after the action. Active navigation/input primitives such as
`navigate`, `click`, `type`, `id_click`, `select_option`, `press_key`, `hover`,
and `scroll` are delegated to Head 5; if a session has no Head 5 primitive
available for one of these actions, the executor fails closed instead of
falling back to raw page navigation or input.
Tools may include `postcondition` or `postconditions` metadata for browser
actions when the expected success signal is specific to the task rather than a
whole-page URL/text delta. Supported checks include `selector_exists`,
`selector_missing`, `value_equals`, `text_contains`, `checked_equals`,
`expanded_equals`, and `url_hash_equals`;
failed postconditions make the action result fail closed and are not
replay-safe.
Head 4 automatically emits selector candidates plus `value_equals`
postcondition/verifier metadata for non-sensitive text-entry controls when a
safe CSS selector can be derived from the accessible name or placeholder.
Sensitive fields such as password, token, and OTP inputs still avoid automatic
value postconditions.
For checkbox, radio, and switch controls, Head 4 emits `checked_equals`
postconditions when Head 2 observed an initial checked state and H4 can derive a
safe selector candidate.
For buttons with observed expanded/collapsed state, Head 4 emits
`expanded_equals` postconditions when it can derive a safe selector candidate.
For links with a discovered `url`/`href`, Head 4 emits `url_hash_equals`
postconditions using only the target URL hash and length, so raw link targets
with query strings are not copied into the tool descriptor.
Page-derived Head 4 tools also include stable metadata for harnesses:
`source_head`, `source_type`, optional `source_ref`, `capability`,
`confidence`, and a redaction-safe `identity` block. Identity fields hash
names, placeholders, selectors, and URL targets instead of copying those values
into replay-oriented metadata.
Structured tools from H1/H3 use the same descriptor contract. `api_call`,
`mcp_call`, MCP-manifest-backed API tools, and `static_data_query` entries carry
source metadata, extraction-vs-remote-mutation capability flags, numeric
confidence, and an `identity` block with hashes for endpoints, MCP tool names,
and embedded app-data source names. Executor metadata may still include raw
endpoint fields such as `meta.url` when required to perform the call; harnesses
should use `meta.identity` for telemetry, replay matching, and logs.
When a browser session is launched, `execution_context.fingerprint_report`
contains Head 5's redaction-safe fingerprint profile report. It includes
`head`, `backend`, `profile_id`, `seed_redacted`, `scripts_applied`,
`script_counts`, `coverage`, `derived_values`, and `internally_consistent`.
The raw session seed is not exposed; canvas and audio noise keys are reported
as hashes.
H7 checkpoint telemetry is exposed as `challenge_events`, an append-only list
with `sequence`, `stage`, `action`, `event`, `outcome`, optional
`challenge_type`, `resolved`, `resolver`, and `elapsed_ms` fields. This lets
harnesses distinguish clear checkpoints from paused/resolved/blocked challenge
flows without parsing logs or relying on the latest `head_checkpoints.H7`
status alone.
One-shot terminal paths expose `terminal`, `kernel_state`, and `session_open`
so harnesses can distinguish a finished, torn-down execution from a live
interactive session exported through `export_dynamic_tools`. When callers are
done with an exported session, `close_session()` returns the same terminal
metadata after advancing the Kernel FSM to teardown.

---

#### `export_dynamic_tools`

```python
async def export_dynamic_tools(
    target: str,
    goal: str = "explore",
    credentials: Optional[Dict[str, str]] = None,
    mode: str = "stealth",
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
    browserbase_project_id: Optional[str] = None,
) -> Dict[str, Any]
```

Runs the pipeline and returns the raw JIT tool schemas plus LangChain `StructuredTool` instances. Unlike `execute`, **the session is kept alive** so the caller can execute tools interactively. During live compilation, H4 emits the canonical capability catalog from the H1/H2/H3 descriptor set and the SDK stores that catalog, its id/name/tool index, and the route plan on the session. On H8 cache hits, Hydra restores the archived capability catalog and route plan when present, preserving stable capability IDs across warm starts.

**Returns:** `Dict[str, Any]`:

| Key | Type | Description |
|-----|------|-------------|
| `session_id` | `str` | Session UUID. Pass to `navigate()`, `refresh_schemas()`, and `close_session()`. |
| `tools` | `list` | Raw JIT tool schema dicts. |
| `langchain_tools` | `list \| None` | LangChain `StructuredTool` instances, or `None` if `langchain-core` is not installed. |
| `schema_version` | `str` | Always `"2.0.0"` in the current release. |
| `capabilities` | `list` | Canonical web capability IR emitted during H4 schema compilation, including H3 `observed_xhr` tools when present, or restored from H8 web memory on compatible cache hits. |
| `route_plan` | `dict` | Structured-first route ordering and fallback reasons for the current catalog, or the archived route plan restored with the catalog. |
| `browser_launched` | `bool` | `False` for cache-backed exports and `True` when a browser session was launched. |
| `h8_memory_summary` | `dict` | Present when H8 web memory was hydrated into the session; contains counts for auth patterns, verified workflows, crawl maps, drift fingerprints, and id maps. |
| `execution_context` | `dict` | Same redaction-safe route/head metadata described above. Kept in the live session so later `navigate()` calls update the same context. |

---

#### `navigate`

```python
async def navigate(
    session_id: str,
    url: str,
) -> Dict[str, Any]
```

Navigates an existing live session to a new URL and regenerates JIT tools for the new page. The session must have been created by `export_dynamic_tools` and not yet closed. `navigate()` updates the session's `execution_context` with a `browser_control` route entry whose reason is `navigate`. The actual browser navigation is dispatched through `ActionExecutor` as the `navigate` action, so Head 5 wraps the page navigation and Head 7 runs pre/post challenge checkpoints before the page is recompiled.

**Returns:** `Dict[str, Any]` with keys `session_id`, `url`, `tools_generated`, `capabilities`, `route_plan`, `status`, `browser_launched`, and `execution_context`.

Raises `ValueError` if `session_id` is not found.

---

#### `close_session`

```python
async def close_session(session_id: str) -> Dict[str, Any]
```

Closes the browser and releases all resources for a session previously opened by `export_dynamic_tools`. If the session exists, `close_session()` transitions the Kernel FSM to `teardown`, deletes the session, and returns terminal `execution_context` metadata. A warning is logged if the session ID is not found; no exception is raised.

**Returns:** `Dict[str, Any]`:

| Key | Type | Description |
|-----|------|-------------|
| `session_id` | `str` | Session UUID passed by the caller. |
| `status` | `str` | `"closed"` when resources were released, or `"not_found"` when the session ID was absent. |
| `execution_context` | `dict \| None` | Terminal context metadata with `terminal=True`, `kernel_state="teardown"`, and `session_open=False` when the session had a context. |

---

#### `memory`

```python
sdk.memory.stats(domain: Optional[str] = None) -> Dict[str, int]
sdk.memory.export(domain: str) -> Dict[str, Any]
sdk.memory.import_(bundle: Dict[str, Any]) -> None
sdk.memory.forget(domain: str) -> None
```

Thin SDK management facade over Head 8 web memory. Storage and redaction checks
remain inside `KnowledgeArchive`; the SDK only exposes domain-scoped operations
for callers that need to inspect, move, or erase learned site state.

`export(domain)` returns auth-pattern shapes, verified workflows, crawl maps,
drift fingerprints, and stable id mappings for one domain. `import_(bundle)`
replays the same H8 validation rules before writing anything. `forget(domain)`
erases profile, replay, content snapshot, capability memory, and web-memory
records for that domain.

---

### Data API

These methods expose Firecrawl/Crawl4AI-style data workflows through the same
SDK, Kernel, compliance, browser, and H6 vault boundaries used by action tools.

#### `scrape`

```python
async def scrape(
    target: str,
    formats: Tuple[str, ...] = ("markdown", "prose", "links", "metadata"),
    cdp_url: Optional[str] = None,
    authenticated: bool = False,
) -> Dict[str, Any]
```

Single-page scrape. Supported formats are `markdown`, `prose`, `links`,
`metadata`, and `html`. When `authenticated=True`, Hydra asks Head 6 for a
domain-locked request signer before extraction and redacts signer-owned secret
values from the returned payload. The result may include redaction-safe
`auth` metadata such as `authenticated`, `source`, `credential_count`, and
`header_names`; it does not include cookie values, bearer tokens, or API keys.

#### `crawl`

```python
async def crawl(
    target: str,
    limit: int = 20,
    max_depth: int = 2,
    same_domain: bool = True,
    formats: Tuple[str, ...] = ("markdown",),
    max_pages: Optional[int] = None,
    include_paths: Optional[List[str]] = None,
    exclude_paths: Optional[List[str]] = None,
    concurrency: int = 5,
    authenticated: bool = False,
) -> List[Dict[str, Any]]
```

Sitemap-seeded BFS crawl with same-domain, include/exclude path, robots, rate,
depth, and concurrency controls. `authenticated=True` is propagated to each
page scrape after the compliance gates pass.

#### `extract`

```python
async def extract(
    target: str,
    schema: Any,
    prompt: Optional[str] = None,
    authenticated: bool = False,
) -> Any
```

Structured extraction for Pydantic models or JSON-schema dictionaries. In paths
that scrape page content, `authenticated=True` reuses the same H6 signer path
as `scrape()` and keeps credential material out of caller-visible results.

---

#### `refresh_schemas`

```python
async def refresh_schemas(
    session_id: str,
    api_results: Optional[Dict[str, Any]] = None,
) -> None
```

Re-compiles the AXTree for the current page and rebuilds the JIT tool list in the session. Called automatically after DOM-mutating actions (click, type) and on `navigate`. Callers can invoke it manually if they need to force a schema refresh mid-session.

`api_results` may supply `fallback_tools` from a prior scout run; pass `None` to skip.

---

### Adapter-Oriented Extraction Methods

These methods open a short-lived browser session, extract data, close the session, and return. They do not keep a session alive.

#### `export_to_langchain`

```python
async def export_to_langchain(
    target: str,
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
) -> "langchain_core.documents.Document"
```

Exports the text content of `target` as a LangChain `Document`. Requires `langchain-core` (`pip install langchain-core`); raises `ImportError` otherwise.

**Returns:** `Document(page_content=<text>, metadata={"source": target, "title": ..., "hydra_session": ...})`

---

#### `export_to_pydantic`

```python
async def export_to_pydantic(
    target: str,
    pydantic_model: type,
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
    authenticated: bool = False,
) -> BaseModel
```

Extracts structured data from `target` into an instance of `pydantic_model`. The field names of the model are used as semantic query keys.

When `authenticated=True`, Head 6 prepares scoped credentials for the target
and redacts signer-owned values before model construction.

`pydantic_model` must be a subclass of `pydantic.BaseModel`; raises `ValueError` otherwise. Requires `pydantic` (`pip install pydantic`).

**Returns:** A populated instance of `pydantic_model`.

---

#### `agentql_query`

```python
async def agentql_query(
    target: str,
    queries: List[str],
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
) -> Dict[str, str]
```

Runs AgentQL-style semantic queries against the live page and returns a dict mapping each query string to its extracted value.

---

#### `dom_rag_query`

```python
async def dom_rag_query(
    target: str,
    query: str,
    top_k: int = 3,
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
) -> List[str]
```

LaVague-inspired DOM RAG: compiles the AXTree into Markdown chunks and returns the `top_k` chunks most semantically relevant to `query`.

---

#### `annotate_and_screenshot`

```python
async def annotate_and_screenshot(
    target: str,
    image_path: str,
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
) -> Dict[str, str]
```

Skyvern-inspired visual annotation: draws numbered bounding boxes over interactive elements, saves the screenshot to `image_path`, and returns a `{element_id: description}` mapping.

---

### Lifecycle Methods

| Method | Signature | Description |
|--------|-----------|-------------|
| `start` | `async def start() -> HydraSDK` | Starts the background cleanup task. Returns `self` for chaining. |
| `stop` | `async def stop() -> None` | Cancels the background cleanup task. |
| `__aenter__` / `__aexit__` | — | Async context manager delegates to `start()`/`stop()`. |

---

## Module-level `execute()`

```python
from hydra_aci.sdk import execute

async def execute(
    target: str,
    goal: str,
    credentials: Optional[Dict[str, str]] = None,
    mode: str = "stealth",
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
    browserbase_project_id: Optional[str] = None,
) -> Dict[str, Any]
```

A convenience wrapper over `HydraSDK.execute()` that reuses a module-level singleton to avoid repeated initialization overhead. The singleton is created on the first call and reused for all subsequent calls in the same process.

**Caution:** The singleton is not thread-safe by default. See issue P1-6 in the production-readiness plan before using from multiple threads concurrently. [TODO: confirm thread-safety status once P1-6 is resolved]

**Example:**

```python
import asyncio
from hydra_aci.sdk import execute

result = asyncio.run(execute("example.com", "Find the pricing page"))
print(result["trace"])
```

---

## MCP Server

Hydra ships a real-time MCP engine plus stdio and local HTTP transport wrappers
for MCP-compliant clients (Claude Desktop, Cursor, Codex, Claude Code, and
similar harnesses). The destination website does not need to expose MCP. Hydra
itself is the MCP server: after navigation it synthesizes MCP tools from
discovered APIs, embedded app data, network observations, accessibility/DOM
structure, and browser-control primitives.

**Start the stdio server:**

```bash
python -m hydra_aci.mcp_server
# or: hydra-mcp
```

**Configure in a client** (`claude_desktop_config.json` or equivalent):

```jsonc
{
  "mcpServers": {
    "hydra": {
      "command": "python",
      "args": ["-m", "hydra_aci.mcp_server"]
    }
  }
}
```

**Start the local HTTP server:**

```bash
python -m hydra_aci.mcp_http_server --host 127.0.0.1 --port 8765
# or: hydra-mcp-http --host 127.0.0.1 --port 8765
```

The HTTP endpoint is `http://127.0.0.1:8765/mcp`. It accepts JSON-RPC POST
requests with `Accept: application/json, text/event-stream`, returns
`202 Accepted` for client notifications or JSON-RPC responses that require no
server reply, and returns `text/event-stream` when one POST produces multiple
ordered server messages such as a tool response followed by
`notifications/tools/list_changed`. If a client sends `Accept:
text/event-stream` without also accepting JSON, Hydra uses the engine streaming
path and can flush request-scoped `notifications/progress` before the final
tool result when the request includes `params._meta.progressToken`. Clients can
call `logging/setLevel` to opt into redaction-safe `notifications/message`
events for MCP tool-call activity and SDK phase checkpoints; Hydra defaults to
warning-level silence for routine operations. A POST
`initialize` without an incoming
session header creates an independent HTTP MCP runtime and returns its
`Mcp-Session-Id`; clients should send that header on later POST requests to keep
the same live browser/tool-catalog session. `DELETE /mcp` with the same header
closes that runtime and releases the Hydra session. Requests with unknown
session ids return `404`. These session runtimes keep their engine state
isolated while sharing one server-owned async loop runner. The HTTP wrapper
keeps a no-header legacy runtime for simple local clients, but session headers
are the preferred path for real MCP harnesses. Hydra defaults to MCP protocol
`2025-11-25`, negotiates
`2025-06-18`, `2025-03-26`, and `2024-11-05` clients during `initialize`, and
echoes the active version as `MCP-Protocol-Version` on HTTP responses. Session
requests with an unsupported `MCP-Protocol-Version` header return `400`.
`GET /mcp` with `Accept: text/event-stream` and a known
`Mcp-Session-Id` returns a bounded SSE stream of redaction-safe catalog
notifications recorded by the engine. The event id format is `catalog:<revision>`;
send `Last-Event-ID: catalog:<revision>` to replay only newer catalog events.
GET without a session header returns `400`, and GET with an unknown session id
returns `404`. Remote browser origins are rejected by default unless added with
`--allow-origin`.

On first `tools/list`, clients receive:

| Tool | Purpose |
|------|---------|
| `navigate` | Opens or reuses the live Hydra session, navigates to a target URL through the SDK path, and compiles page/API/browser capabilities into session-specific tools. |
| `hydra_execute` | Runs a one-shot autonomous task where Hydra chooses the route end to end and tears down its temporary session. |
| `hydra_mount` | Mounts a target as a persistent web capability workspace and returns the canonical capability catalog. |
| `hydra_probe` | Mounts a target for browser-as-probe discovery, returns direct capabilities separately from browser-action fallbacks, and keeps the session open without executing a generated tool. |
| `hydra_refresh` | Re-scouts the mounted session and refreshes tools, capabilities, and route plan. |
| `hydra_call_tool` | Calls a mounted capability by canonical id, namespaced capability name, or original tool name. |
| `hydra_inspect_session` | Returns redaction-safe session, capability, and route-plan metadata for the current mount. |
| `hydra_memory` | Returns H8 memory stats, exports a domain memory bundle, or forgets all stored state for a domain. |

After a successful `navigate`, `tools/list` also includes synthesized JIT tools
for the current target. These can come from a destination-native API or MCP
surface when one exists, but they do not require website cooperation. Ordinary
pages are compiled into MCP-callable tools through Hydra's Heads.

Internally, `hydra_aci.mcp_engine.RealtimeMCPEngine` owns the active session id,
tool/resource catalog fingerprints, monotonic catalog revisions, in-flight
request cancellation, request-scoped progress notifications, redaction-safe MCP
log notifications, redaction-safe SDK phase events, and redaction-safe
list-change events. The stdio and HTTP servers delegate JSON-RPC requests to the
engine and emit responses plus `notifications/tools/list_changed` and
`notifications/resources/list_changed` notifications in order when visible
catalogs change. The stdio server prints each yielded engine message
immediately, so progress/logging notifications can arrive before the final
result for stdio MCP harnesses. HTTP clients can also open a bounded GET SSE
stream to replay catalog notifications by revision. When `hydra_execute` runs
through the SDK, progress/log streams can include bounded context checkpoints
for state transitions, Head status, selected route, browser launch state,
challenge status, and terminal teardown. These events omit raw targets, goals,
page text, tool arguments, credentials, cookies, and tokens.
Clients that ignore list-change
notifications can safely poll `tools/list` after `navigate` or after any action
that may mutate page state.

The engine also exposes read-only MCP resources so harnesses can inspect the
mounted Hydra surface without calling a browser action. Before navigation,
`resources/list` returns `hydra://hydra/capabilities` and
`hydra://hydra/tools/static`. After `navigate`, it also returns
`hydra://session/current`, `hydra://session/current/tools`,
`hydra://session/current/capabilities`,
`hydra://session/current/route-plan`,
`hydra://session/current/tool-catalog-events`, and per-tool resources under
`hydra://session/current/tools/{tool_name}`. `resources/read` returns JSON
content for those URIs. `resources/subscribe` records a content fingerprint for
an existing resource and emits `notifications/resources/updated` when a later
Hydra action changes that resource's redaction-safe content; `resources/unsubscribe`
stops those updates. Session metadata contains target origin, URL/path hashes
and lengths, query parameter names, tool counts, and catalog revisions; it does
not include raw page text, raw goals, credential values, cookies, or raw URL
query values.

The same engine exposes static MCP prompt templates. `prompts/list` currently
returns `hydra_execute_web_task`, `hydra_mount_web_session`, and
`hydra_inspect_current_session`. `prompts/get` returns ordinary MCP prompt
messages that tell a harness how to call `hydra_execute`, `navigate`,
`tools/list`, `resources/list`, `resources/read`, and `resources/subscribe`
for the chosen workflow. These prompts do not add a second planner; they are
client-facing guidance over the same SDK/Kernel runtime.

Supported MCP methods and notifications:

| Method | Behavior |
|--------|----------|
| `initialize` | Returns Hydra server info, negotiated protocol version, `tools.listChanged=true`, `resources.listChanged=true`, `resources.subscribe=true`, `prompts.listChanged=false`, and logging support. |
| `logging/setLevel` | Sets the minimum MCP log level (`debug`, `info`, `notice`, `warning`, `error`, `critical`, `alert`, or `emergency`). Routine info logs are silent until clients opt in. |
| `notifications/initialized` | Accepted as a client lifecycle notification; no response is emitted. |
| `notifications/cancelled` | Cancels an in-flight request by `params.requestId` when possible; no response is emitted, and a successfully cancelled request emits no late result. |
| `notifications/message` | Server log notification emitted when the configured level allows it. Data is bounded operational metadata such as event name, request id, session id, tool name, catalog revision, message count, and redaction-safe SDK context checkpoints; tool arguments, target text, goal text, page text, credentials, and raw secrets are not included. |
| `notifications/progress` | Server notification emitted for active requests that include `params._meta.progressToken`; stdio and HTTP event-stream-only clients receive these before the final result when the engine can stream them. For `hydra_execute`, progress messages can include SDK context checkpoints such as `Hydra phase: scout`, `Hydra H1: api_surface_found`, and `Hydra route selected: api_call`. |
| `notifications/resources/list_changed` | Server notification emitted after `navigate` or a catalog-changing tool call when the visible MCP resource list changed. |
| `notifications/resources/updated` | Server notification emitted for subscribed resource URIs when the redaction-safe resource content changes. |
| `ping` | Returns an empty JSON-RPC result for MCP client liveness checks. |
| `prompts/list` | Returns HYDRA workflow prompts: `hydra_execute_web_task`, `hydra_mount_web_session`, and `hydra_inspect_current_session`. |
| `prompts/get` | Returns one prompt's MCP messages. Unknown prompts return JSON-RPC `-32602`; missing required prompt arguments also return `-32602`. |
| `resources/list` | Returns read-only JSON resources for Hydra capabilities, static tools, and, after navigation, the current session, current tool catalog, per-tool schemas, and catalog events. |
| `resources/read` | Reads one listed resource URI and returns JSON content. Unknown resources return JSON-RPC `-32002` with the requested URI in `error.data`. |
| `resources/subscribe` | Subscribes to an existing resource URI. Missing or unknown resources return JSON-RPC `-32002`; missing `uri` returns `-32602`. |
| `resources/unsubscribe` | Stops update notifications for a resource URI. Missing `uri` returns `-32602`; unsubscribing an untracked URI is a no-op success. |
| `tools/list` | Returns `navigate`, `hydra_execute`, `hydra_mount`, `hydra_probe`, `hydra_refresh`, `hydra_call_tool`, `hydra_inspect_session`, `hydra_memory`, and any synthesized session tools. |
| `tools/call` | Dispatches static Hydra tools or synthesized dynamic tools through the shared SDK/Kernel runtime. `name` must be a non-empty string and `arguments` must be an object; malformed tool calls return MCP `{content, isError}` tool errors with a precise message. |

Unsupported request methods return JSON-RPC `-32601`. Malformed JSON lines
return JSON-RPC `-32700`.

`hydra-setup` is the one-command public setup entry point. It delegates to
`hydra-connect setup`, writes MCP server declarations for one or many harnesses,
and can run verification unless `--no-verify` is supplied. For example:

```bash
hydra-connect doctor --json
hydra-setup --all --no-verify
hydra-connect setup codex claude-code cursor --session-smoke
hydra-connect verify codex --execute-smoke --json
hydra-connect uninstall codex
```

`hydra-connect doctor` returns a first-run readiness report with package import
health, MCP stdio module launchability, console-script visibility, configured
harness counts, authorization status, remediation, and next steps. `ok=true`
means Hydra itself can run; `readiness.ready_for_harness_use` separately tells
whether a harness config already contains Hydra.

`hydra-connect uninstall <harness>` removes only Hydra's MCP server declaration
from the selected harness config and preserves unrelated server entries.

`hydra-connect verify --realtime-smoke --json` records whether the configured
stdio harness received generic progress/log events and Hydra-specific phase
progress before the final response. The `realtime_smoke` block includes
`phase_progress_received`, `phase_progress_before_response`,
`context_log_received`, `context_log_before_response`, and sampled
`phase_messages` such as `Hydra phase: scout` or `Hydra route selected:
api_call`.

---

## Framework Adapter Entry Points

Hydra ships class-based adapters for MCP, OpenAI, Anthropic, Gemini, Bedrock,
AutoGen, CrewAI, Hermes, KimiClaw, AntiGravity, and OpenClaw, plus module-level
LangChain helpers. The canonical entry point for mounted-site tools is
`from_capabilities(capabilities)`: each adapter translates the same Web
Capability IR into its native tool shape. Existing `format_tools(session_id)`
methods remain compatible wrappers; they prefer `session["capabilities"]` when
present and fall back to legacy `session["jit_tools"]`.

| Framework | Import path | Primary entry point |
|-----------|-------------|---------------------|
| MCP | `hydra_aci.adapters.mcp.MCPAdapter` | `adapter.from_capabilities(capabilities)` or `adapter.format_tools(session_id)` |
| OpenAI | `hydra_aci.adapters.openai.OpenAIAdapter` | `adapter.from_capabilities(capabilities)` |
| Anthropic | `hydra_aci.adapters.anthropic.AnthropicAdapter` | `adapter.from_capabilities(capabilities)` |
| Google Gemini | `hydra_aci.adapters.gemini.GeminiAdapter` | `adapter.from_capabilities(capabilities)` |
| AWS Bedrock | `hydra_aci.adapters.bedrock.BedrockAdapter` | `adapter.from_capabilities(capabilities)` |
| LangChain | `hydra_aci.adapters.langchain_tools` | `from_capabilities(capabilities)`, `get_dynamic_tools(session_id, sdk)` |
| CrewAI | `hydra_aci.adapters.crewai.CrewAIToolAdapter` | `adapter.from_capabilities(capabilities)` |
| AutoGen | `hydra_aci.adapters.autogen.AutoGenAdapter` | `adapter.from_capabilities(capabilities)` |
| OpenClaw | `hydra_aci.adapters.openclaw.OpenClawAdapter` | `adapter.from_capabilities(capabilities)` |
| Hermes | `hydra_aci.adapters.hermes.HermesAdapter` | `adapter.from_capabilities(capabilities)` |
| KimiClaw | `hydra_aci.adapters.kimiclaw.KimiClawAdapter` | `adapter.from_capabilities(capabilities)` |
| AntiGravity | `hydra_aci.adapters.antigravity.AntiGravityAdapter` | `adapter.from_capabilities(capabilities)` |

Adapters normalize capabilities through `BaseAdapter.capabilities_to_tool_descriptors()`,
which preserves names, descriptions, JSON schemas, and redaction-safe Hydra
metadata such as capability id, source head, source type, side-effect class,
confidence, verifier, fallback chain, and redaction policy. Strict provider
formats such as OpenAI, Anthropic, Gemini, and Bedrock keep their public schema
envelopes unchanged; metadata-friendly formats such as MCP, AutoGen, CrewAI,
Hermes, KimiClaw, AntiGravity, and OpenClaw include Hydra metadata in their
native extension fields.

**LangChain example:**

```python
from hydra_aci.adapters.langchain_tools import get_langchain_tools
from langchain.agents import initialize_agent

tools = get_langchain_tools()
agent = initialize_agent(tools, llm, agent="zero-shot-react-description")
```

**Dynamic LangChain tools (per-page, from a live session):**

```python
from hydra_aci.adapters.langchain_tools import get_dynamic_tools

result = await sdk.export_dynamic_tools("example.com")
lc_tools = get_dynamic_tools(result["session_id"], sdk)
# Use lc_tools with any LangChain agent, then:
await sdk.close_session(result["session_id"])
```

---

## Configuration — `HydraConfig`

```python
from hydra_aci.config import HydraConfig
```

All SDK behavior is controlled via `HydraConfig`. Key fields:

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `vault_key` | `str` | env `HYDRA_VAULT_KEY` | Base64-encoded 32-byte AES-256-GCM key for the Security Vault. Head 6 decodes the string before use; omit it for in-memory-only credentials. |
| `hitl_interactive` | `bool` | `False` | Whether Head 7 may prompt the terminal operator for manual CAPTCHA solving. |
| `capsolver_api_key` | `str` | env `CAPSOLVER_API_KEY` | CapSolver API key for automated CAPTCHA solving (authorized use only). |
| `twocaptcha_api_key` | `str` | env `TWOCAPTCHA_API_KEY` | 2Captcha API key for automated CAPTCHA solving (authorized use only). |
| `enable_replay` | `bool` | `True` | Whether `run()` may read/write Head 8 execution traces for deterministic replay. Env: `HYDRA_ENABLE_REPLAY`. |
| `require_replay_verification` | `bool` | `False` | When `True`, new replay trace writes are audit-only unless a verifier explicitly passes. Env: `HYDRA_REQUIRE_REPLAY_VERIFICATION`. |
| `scout_timeout_seconds` | `int` | `5` | Per-request timeout used by Head 1 Protocol Scout when probing well-known API/MCP/spec paths, GraphQL, root HTML, advertised specs, and sitemaps. Env: `HYDRA_SCOUT_TIMEOUT`. |
| `scout_max_concurrent` | `int` | `3` | Maximum concurrent Head 1 discovery fetches per target. Env: `HYDRA_SCOUT_MAX_CONCURRENT`. |
| `scout_max_retries` | `int` | `1` | Retry budget for transient Head 1 discovery fetch failures. A value of `1` means one retry after the first failed attempt. Env: `HYDRA_SCOUT_MAX_RETRIES`. |
| `sniffer_max_calls` | `int` | — | Maximum XHR/Fetch calls for the Network Sniffer to record per session. |
| `archive_db_path` | `Path` | — | Path to the SQLite Knowledge Archive database file. |
| `screenshots_dir` | `Path` | — | Directory where per-session screenshots are saved. |

For a full field listing, see the `HydraConfig` dataclass in `hydra_aci/config.py`.

---

## Authorized-Use Gating

Certain capabilities — automated CAPTCHA solving (Head 7) and retained credential-capture paths — require an explicit authorized-use declaration. As of the production-readiness plan (2026-06-12), these capabilities are gated behind the `HYDRA_AUTHORIZED_USE=1` environment variable and a per-domain `HYDRA_AUTHORIZED_DOMAINS` allowlist. Calling them without the flag raises `AuthorizationError` and logs at CRITICAL level. See [AUP.md](../AUP.md) and the [production-readiness plan](plans/2026-06-12-hydra-production-readiness.md) for details.

---

*This document was generated from the HEAD source on 2026-06-12. Items marked [TODO: confirm] reflect open issues tracked in the production-readiness plan.*
