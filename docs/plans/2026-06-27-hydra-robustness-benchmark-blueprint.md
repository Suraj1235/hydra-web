# Hydra Robustness and Benchmark Blueprint

> **For Codex:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Turn Hydra from a strong early-beta ACI into a cohesive, benchmark-proven agentic web layer.

**Architecture:** Hydra should route every web task through the highest-structure surface available: existing MCP/API, discovered OpenAPI/GraphQL/MCP, embedded app data, inferred network API, semantic DOM, browser action, then HITL. The Kernel must make that route deterministic and auditable across SDK, MCP, and harnesses.

**Tech Stack:** Python async SDK, Playwright/CDP, stdio MCP, SQLite archive, local benchmark harness, optional competitor adapters for browser-use, Firecrawl, Lightpanda, Crawl4AI, Scrapling, and Playwright baselines.

---

## 1. Current Verdict

Hydra succeeds where it matters most for the vision: it is not just another browser controller. H1 can discover OpenAPI, GraphQL, Streamable HTTP MCP, `llms.txt` structured references, sitemap, and embedded app data. H2 compiles accessibility trees and prose markdown. H3 infers JSON APIs from network traffic. H4 generates typed tools. H5, H6, H7, and H8 provide camouflage, vault, challenge routing, cache, drift, and replay primitives. The SDK and MCP server already expose enough of this to be usable by agent harnesses.

Hydra still lags in the organism layer, but the highest-risk runtime cracks are closing. `execute()`, `run()`, MCP/SDK `navigate`, exported session tools, SDK utility sessions, and H8 background crawl now share the execution context and governed browser action path. H5 now emits a redaction-safe per-session fingerprint consistency report through Kernel sessions and SDK execution metadata. The MCP surface now has a transport-neutral `RealtimeMCPEngine` that owns the active session id, synthesized tool/resource catalog fingerprints, resource subscription fingerprints, protocol negotiation, request-scoped progress notifications, redaction-safe SDK phase progress, redaction-safe MCP log notifications, in-flight cancellation, monotonic revision events, ordered `tools/list_changed` / `resources/list_changed` / `resources/updated` notifications, read-only MCP resources for Hydra capabilities, static tools, the current session, the current/per-tool catalog, and catalog events, plus static MCP prompts for one-shot execution, live web-session mounting, and current-session inspection; `hydra_aci.mcp_server` is a streaming stdio wrapper over that engine, and `hydra_aci.mcp_http_server` exposes isolated HTTP sessions on one server-owned async loop runner with live event-stream progress/logging for clients that request it. This keeps the central promise intact: Hydra exposes an MCP interface to ordinary unchanged websites rather than depending on destination-side MCP adoption. H8 replay safety now has a built-in deterministic evidence verifier for extraction/API/MCP/static-data style traces, URL-change and hashed visible-text-change evidence for browser actions, opt-in browser postcondition evidence, H4-generated postcondition metadata for safe text-entry, checked-state controls, expanded-state disclosure controls, and hashed link-target navigation, plus fingerprint-aware replay filtering for browser-backed runs; remaining runtime work is concentrated in graded replay-drift proof across more route types, broader automatic verifier generation beyond these first safe control classes, and making the structured-first route selection deeper across more web app surfaces. Benchmark code now has a runnable 5-task smoke suite, a 13-task registry, stdlib refapp fixtures for drift/docs/scrape/extract/crawl, a Hydra live sanity path with 12/12 eligible local-13 passes when no LLM key is configured, and a Playwright+H5 stealth live sanity path with 9/9 applicable passes; competitive proof still requires browser-use availability, k-run live evidence, and raw logs.

The project should not claim it beats browser-use, Firecrawl, Lightpanda, Crawl4AI, Scrapling, or Playwright yet. The honest claim today is: Hydra has a distinctive structured-first architecture and an early runnable smoke harness; competitive superiority remains unproven until live, raw-log-backed runs exist.

## 2. Red-Team Synthesis

**Optimist:** Hydra's edge is real because competitors generally start from either human UI control or extraction APIs. Hydra can often skip the browser by turning existing web contracts into tools, then fall back through semantic DOM and browser control only when necessary. This is the right architecture for making the internet feel like CLI/MCP surfaces to agents.

**Skeptic:** Architecture is not product proof. A model does not care that there are eight heads if orchestration leaks state, secrets, or direct Playwright calls. A benchmark does not care that docs are ambitious if competitor adapters are unavailable or result artifacts are synthetic. A public claim like "X% of the web is usable by AI" will be attacked unless it is defined as a measured task-site sample with confidence intervals.

**Resolution:** Build two tracks in lockstep. Track A makes Hydra internally coherent: one kernel lifecycle, enforced head boundaries, replay-safe traces, and typed route-selection logs. Track B makes Hydra externally credible: benchmark harness cleanup, real competitor adapters, preregistered task-site pairs, and raw result archives. Do not publish broad numbers until both tracks are green.

## 3. Definition: AI-Usable Web

Do not measure "websites" as binary usable/unusable. Measure task-site pairs.

A task-site pair is AI-usable when an agent receives only the URL, allowed credentials if needed, and a natural-language objective, then completes the objective within budget with no hidden hints, no human intervention, no leaked secrets, and a deterministic verifier confirms success.

Primary categories:

- Read/extract: retrieve information from a page or embedded data.
- Crawl/discover: enumerate links/pages under a bounded scope.
- Search/filter: query a catalogue, docs site, dashboard, or dataset.
- Form/action: complete a web workflow.
- Authenticated workflow: log in and use a protected surface with vault-managed secrets.
- Dynamic SPA/lazy-load: handle client-rendered state.
- Drift/replay: repeat a task after layout or route changes.

The headline statistic should be phrased as:

> In a preregistered benchmark of N task-site pairs, the baseline agent completed A% (95% CI: L-U). Hydra completed B% (95% CI: L-U), a delta of D percentage points.

Only after a stratified, externally reviewable sample is large enough should any copy refer to "the web" rather than "our benchmark sample."

## 4. North-Star Runtime

Every public surface should use the same lifecycle:

1. `prepare`: normalize target, load policy, allocate session id, initialize trace.
2. `scout`: H1 probes structured surfaces without browser launch.
3. `route`: select API/MCP/static-data/browser path with explicit fallback reason.
4. `launch`: only if needed, create Enclave and attach H3/H5/H6/H7.
5. `compile`: H2/H3/H4 generate typed tools with stable identity and confidence.
6. `plan_execute_verify`: choose a tool, execute through ActionExecutor, run H7 checks before and after browser actions, verify progress, refresh tools when needed.
7. `archive`: H8 saves redacted traces, profiles, tool sets, metrics, and replay-safe actions.
8. `teardown`: close enclave, isolate/clear session state, emit terminal FSM state.

Every route decision should be traceable:

- `route_selected`: `api_call`, `mcp_call`, `static_data_query`, `network_inferred_api`, `dom_tool`, `browser_control`, or `hitl`.
- `browser_launched`: boolean.
- `fallback_reason`: missing required argument, auth required, spec invalid, no verifier, drift, challenge, unsupported transport, etc.
- `head_checkpoints`: H1/H2/H3/H4/H5/H6/H7/H8 statuses.

## 5. Per-Head Robustness Work

### H1 Protocol Scout

- Add config-driven timeout, retry, and concurrency budgets. **Status:** implemented for Head 1 Scout. `HydraConfig` exposes `scout_timeout_seconds`, `scout_max_concurrent`, and `scout_max_retries` via constructor fields and `HYDRA_SCOUT_TIMEOUT`, `HYDRA_SCOUT_MAX_CONCURRENT`, and `HYDRA_SCOUT_MAX_RETRIES` env vars. `HydraSDK` passes the shared config into H1, and Scout applies the same timeout/retry/concurrency budget to well-known path probes, GraphQL, root HTML discovery, advertised OpenAPI specs, AI-plugin follow-through, and sitemap fetches.
- Expand structured app data: Remix loader data, SvelteKit payloads, Astro islands, React Server Components/Flight streams, Apollo/Relay cache blobs, tRPC metadata, and common route manifests. **Status:** H1 now extracts bounded/redacted Remix `window.__remixContext`, SvelteKit `data-sveltekit-fetched` JSON scripts, Astro island props, Next/React Flight chunks, Next build manifests, Apollo/Relay client caches, tRPC state, and common route manifests in addition to Next.js, Nuxt, and JSON-LD. Deeper RSC model decoding and broader framework-specific route-manifest variants remain open.
- Add explicit discovery reports for skipped/invalid specs instead of silent fallback. **Status:** implemented for H1's well-known OpenAPI/Swagger paths, including `.well-known` OpenAPI/Swagger variants, Swagger UI spec references, root-advertised specs, `llms.txt` structured references, AI-plugin manifests/specs, and MCP-like manifests. `discovery_reports` entries carry bounded `source`, `status`, `reason`, and optional URL/path/detail/status metadata without response bodies or schema payloads. Direct OpenAPI-looking paths no longer set `api_found=True` unless the fetched document parses as OpenAPI/Swagger. `llms.txt` / `llms-full.txt` links that look like OpenAPI/Swagger/API-docs/MCP/AI-plugin surfaces now feed into the same advertised structured-reference fetch path, including HTTP-callable MCP manifests.
- Improve argument binding for nested JSON bodies, enum fields, auth headers, GraphQL variables, schema defaults/examples, and path/query/body separation. **Status:** implemented for OpenAPI/MCP/API-first scalar, array, enum, nested object, composed object, bearer header, OpenAPI/Swagger `apiKey` header/query/cookie security schemes, OpenAPI HTTP bearer/basic security schemes, Swagger 2 basic auth, OAuth2/OpenID Connect bearer-token handoff from caller-provided credentials loaded through H6, same-session-cookie, safe schema defaults, preserved examples metadata, generated nested OpenAPI object/array/composed request schemas, root `allOf` body merging, root `oneOf` / `anyOf` polymorphic bodies via synthetic unwrapped `body`, property-level `oneOf` / `anyOf` branches, and typed GraphQL scalar/list/enum/input-object variables. Unsupported protected OpenAPI operations now carry `auth_required` / `unsupported_auth_schemes` metadata and cause API-first to fall back before a speculative no-token call. Remaining H1 binding gaps are OAuth-style negotiation/consent, other unsupported security schemes, and live auth handoff benchmarks.
- Add destination MCP transport validation for Streamable HTTP, SSE, and detection-only reports for stdio/WebSocket until live transports are supported. **Status:** Streamable HTTP MCP manifests now generate `mcp_call` descriptors with the advertised protocol version preserved for the ActionExecutor JSON-RPC handshake. Classic MCP-over-SSE manifests also generate `mcp_call` descriptors; ActionExecutor opens the advertised SSE stream, reads the server-announced message endpoint, posts JSON-RPC `initialize`, `notifications/initialized`, and `tools/call` messages to that endpoint, and reads JSON-RPC responses from the stream. H1 probes both `/.well-known/mcp/server.json` and `/.well-known/mcp.json`, and still follows MCP manifests advertised through root Link/HTML/`llms.txt` structured references. Manifests that only advertise stdio, WebSocket, or other unsupported bidirectional transports are no longer mislabeled as plain `api_call` tools; H1 records a bounded `discovery_reports` entry with `reason=unsupported_transport` and the concrete transport type so the route can fall back transparently while preserving evidence that an agent-native surface exists.

### H2 AXTree Compiler

- Make fallback quality visible. Stub fallback should be a degraded status, not a hidden success.
- Preserve stable refs, roles, names, labels, nearby text, URL, and selector candidates for H4.
- **Status:** aria-snapshot parsing now preserves bracketed checked and expanded state for controls, so H4 can generate deterministic checked-state and expanded-state verifiers from the same state CDP/native snapshots already expose.
- Add extraction-quality metrics: node count, duplicate text ratio, markdown token estimate, and compile latency.
- Add integration fixtures for large pages, shadow DOM, iframes, aria snapshots, and CDP fallback.

### H3 Network Sniffer

- Redact or drop raw request bodies before archive; keep schemas and safe defaults only.
- Separate observed defaults from replay arguments with secret classification.
- Merge multi-sample schemas with confidence and sample counts.
- Add auth-aware API tools that borrow cookies through H6 without exposing cookie values.
- Add tests where XHR contains credentials in headers, query strings, and body.

### H4 Schema Engine

- Promote tool identity from "accessible name" to a stable tool descriptor: role, ref, selector candidates, endpoint, source head, confidence, and verifier.
- **Status:** page-derived H2 tools now carry `source_head`, `source_type`, optional `source_ref`, `capability`, numeric `confidence`, and a redaction-safe `identity` block with hashes for labels, placeholders, selectors, and URL targets. Safe text-entry tools include selector candidates and `value_equals` postcondition/verifier metadata when H4 can derive a safe selector from accessible names or placeholders. Checkbox, radio, and switch tools include selector candidates and `checked_equals` postcondition/verifier metadata when H2 observed an initial checked state. Buttons with observed expanded/collapsed state include selector candidates and `expanded_equals` postcondition/verifier metadata. Link tools with discovered `url`/`href` targets include `url_hash_equals` verifier metadata using only target URL hash/length, not the raw href. H1/H3 structured tools now get the same descriptor contract for API, MCP, MCP-manifest, and embedded app-data surfaces, including source metadata, capability flags, numeric confidence, and redaction-safe identity hashes. Sensitive fields are excluded from automatic value postconditions. Broader click/control verifier generation is still open.
- Add capability taxonomy: extraction, navigation, mutation, auth, challenge, unsafe/elevated. **Status:** page-derived H2 tools are tagged as `mutation` or `navigation`; extraction/auth/challenge/elevated taxonomy remains open.
- Make the 100-tool cap rank by goal relevance, source confidence, actionability, and safety. **Status:** implemented for H4 budget selection. Goal mode ranks by lexical relevance first, then safer capability, numeric confidence, and actionability. No-goal mode keeps interactive controls ahead of non-interactive tools, then uses the same descriptor-quality signals inside each lane.
- Emit routeable tools for crawl/map/extract/scrape as first-class public SDK capabilities.

### H5 Camouflage

- Route every active browser navigation/input primitive through H5, including deterministic controls such as `id_click`, `select_option`, `press_key`, `hover`, and direct form fills.
- Add backend self-tests for Chromium scripts, Patchright, Camoufox, Lightpanda CDP, and Browserbase.
- Emit a per-session fingerprint consistency report. **Status:** implemented for `BrowserEnclave.get_fingerprint_report()`, Kernel session `fingerprint_report`, and SDK `execution_context.fingerprint_report`. The report includes backend, profile id, script counts, coverage booleans, synthetic derived values, and an internal consistency flag while redacting the raw seed and hashing canvas/audio noise keys.
- Keep aggressive settings configurable, but make the active profile auditable.

### H6 Security Vault

- Keep secrets out of prompts, traces, benchmark logs, and archives.
- Add credential scopes: domain, path, tool, session, and expiry. **Status:** implemented in H6 for secrets with redaction-safe scope metadata, fail-closed reads on missing/mismatched scope, expiry blocking before decryption, encrypted persistence of metadata alongside secrets, and pruning of expired secrets. SDK-loaded `execute(..., credentials=...)` values are now session-scoped before API-first binding or browser injection. Remaining work is higher-level policy for choosing durable credential scope defaults across account brokers and OAuth/session import flows.
- Add auth recipes: login form, bearer token, cookie import, OAuth-style browser session, and API key header. **Status:** bearer `Authorization`, generated OpenAPI HTTP bearer/basic and Swagger 2 basic auth, caller-provided credentials loaded through H6 for bearer/basic/API-key/OAuth2/OpenID Connect bearer-token auth before browser launch, H6 same-session cookies, and OpenAPI/Swagger `apiKey` header/query/cookie spec handoff are implemented in the API-first path. OAuth consent/session brokering and otherwise unsupported protected API tools still surface explicit auth-required fallback reasons; packaged user-facing auth recipes remain open.
- Verify redaction at SDK response, H3 capture, H8 archive, MCP response, and benchmark log boundaries.

### H7 HITL Router

- Make challenge detection a normal execution checkpoint before and after every browser action.
- Represent challenges as FSM substates or typed blocking events.
- Add local challenge fixtures for MFA, OTP, Turnstile-like widget markup, iframe challenges, and 3DS-style pages.
- Record challenge route, pause/resume time, and final outcome in the trace.

### H8 Knowledge Archive

- Fix live drift validation: do not compare cached fingerprint to itself and call it fresh drift detection. **Status:** no-browser cache hits are now labeled `drift_unchecked`; `_check_cache()` only calls `check_drift()` when a fresh fingerprint/AXTree is supplied.
- Separate cache hit, replay hit, API-first hit, and static-data hit in metadata.
- Compute archive success from actual execution outcomes, not from code path optimism. **Status:** SDK trace writes now compute `success` from every trace entry instead of assuming success by code path.
- Store replay plans only when arguments are replay-safe and verifiers passed. **Status:** H8 now stores `replay_safe` separately from `success` plus `verification_status` (`passed`, `failed`, `unverified`, `not_required`) and `trace_fingerprint_hash` for browser-backed traces. Traces containing `[REDACTED]`, failed/partial outcomes, failed verifier status, required-but-missing verifier status, or a stale/missing fingerprint when the current page fingerprint is known are retained as non-replayable audit records or excluded from `has_replay()` / `get_replay_plan()`. `HYDRA_REQUIRE_REPLAY_VERIFICATION=1` makes SDK replay writes audit-only unless a verifier passes. The built-in deterministic `TraceVerifier` passes traces with inspectable evidence from extracted content, static-data path/query results, API/MCP responses, semantic extraction hits, screenshots/PDF paths, visual marker maps, browser-action `post_action_evidence` showing a real URL change or bounded visible-text hash change, or passed tool postconditions. Raw visible text is not stored. Postcondition evidence supports selector existence/absence plus value/text/checked-state/expanded-state/hash-only URL checks, stores selector hashes/lengths and value/text lengths rather than raw selectors or raw typed values, and makes the action fail closed if a declared postcondition is not met. Unannotated action workflows whose success is not visible in URL/text deltas and not covered by H4's safe text-entry, checked-state, expanded-state, or hashed link-target postconditions remain unverified until richer automatic task-specific verifiers are generated.
- Add retention, compaction, and trace versioning tests.

## 6. Cohesive HYDRA Framework

Add a shared execution contract:

```python
HydraExecutionContext(
    session_id,
    target,
    goal,
    state,
    route,
    head_status,
    trace,
    verifier,
    secrets_scope,
)
```

All heads should read/write through this context instead of ad hoc session dict keys. The Kernel owns transitions; heads own observations and actions inside their boundaries. SDK, MCP, WebSocket, and harness adapters become thin callers into the same runtime.

**Status:** Phase 1 context slices implemented for `sdk.execute()`, `sdk.run()`, `export_dynamic_tools()`, SDK/MCP-backed `navigate()`, lower-level dynamic tool execution through `ActionExecutor`, SDK utility page sessions, and H8 background crawl. `HydraExecutionContext` now records redaction-safe route metadata for cache hits, API-first structured calls (`api_call`, `mcp_call`, `static_data_query`), replay hits, browser fallback, live run loops, dynamic-tool export sessions, navigation, dynamic browser actions, and archive/teardown. Browser actions mark H5 enforcement and run H7 challenge checks before and after execution. H5 launch paths attach a redaction-safe fingerprint consistency report to Kernel sessions and `execution_context.fingerprint_report`; the compact H5 checkpoint detail also carries profile id/backend when available. H7 now appends typed `challenge_events` for clear checkpoints, detected challenge pauses, resolved resumes, and blocked outcomes on ActionExecutor-dispatched browser actions. Active navigation/input primitives (`navigate`, `click`, `type`, `id_click`, `select_option`, `press_key`, `hover`, and `scroll`) are delegated to Head 5 and fail closed when H5 is unavailable. SDK launch, `run()`, public `navigate()`, short-lived utility sessions, and H8 background crawl now dispatch page navigation through the shared `ActionExecutor` `navigate` action. ActionExecutor also attaches `post_action_evidence` when an active browser action produces a real URL change, bounded visible-text hash change, or passed opt-in/H4-generated postcondition, giving the deterministic verifier proof paths for navigational, visible DOM-changing, and task-specific selector/value/text/checked-state/expanded-state/hash-only URL workflows without storing raw page text, raw selectors, raw href targets, or raw typed values. Declared postcondition failure makes the action fail closed. Head 4 now normalizes H1/H3 structured descriptors (`api_call`, `mcp_call`, MCP-manifest-backed API calls, and `static_data_query`) with source metadata, extraction-vs-remote-mutation capability flags, numeric confidence, and redaction-safe identity hashes, while keeping executor-required endpoint fields outside the identity block. No-browser cache hits are explicitly labeled `drift_unchecked`, and `_check_cache()` no longer compares cached fingerprints to themselves. H8 trace rows now separate actual `success` from `replay_safe` and `verification_status`, store `trace_fingerprint_hash` for browser-backed traces, and exclude redacted, partial, verifier-failed, required-but-unverified, or current-fingerprint-mismatched traces from replay while retaining audit records; SDK trace logging now runs the deterministic `TraceVerifier` before archive writes. One-shot terminal paths now expose `terminal`, `kernel_state`, and `session_open`, and `run()` advances the Kernel FSM through discovering, ingesting, executing, and teardown. Exported interactive sessions remain non-terminal while live; `close_session()` now advances them to Kernel teardown and returns terminal context metadata. MCP stdio teardown delegates to `sdk.close_session()` instead of directly closing enclaves or deleting Kernel sessions, keeping harness teardown aligned with SDK lifecycle semantics. The returned metadata intentionally omits raw goal/target text. Remaining runtime-unification work: broader automatic postcondition/verifier generation beyond safe text-entry, checked-state, expanded-state, and hashed link-target controls plus graded replay-drift proof across more route types.

Add invariant tests:

- No active browser navigation/input action executes without H5 unless explicitly declared non-interactive. **Status:** covered for ActionExecutor-dispatched `navigate`, `click`, `type`, `id_click`, `select_option`, `press_key`, `hover`, and `scroll`; SDK launch, `run()`, public `navigate()`, short-lived utility sessions, and H8 background crawl all route page navigation through the same Head 5 primitive. Browser launch paths now also expose the H5 fingerprint report in session/context metadata.
- No challenge signal is ignored after H7 detection. **Status:** ActionExecutor browser actions now record detected, resolved, and blocked challenge events and block execution when resolution fails.
- No secret-like value appears in returned trace, archive, benchmark log, or MCP response. **Status:** SDK/run traces, H8 archive writes, H3 endpoint metadata, structured logs, executor MCP calls, and benchmark JSON/Markdown result notes/action logs have redaction coverage; benchmark token-count metrics remain visible while secret-like fields and key/value text are scrubbed.
- No session reaches archive without a terminal FSM state. **Status:** covered for API-first success and browser archive/teardown paths; temporary API-first fallback sessions now transition to teardown before deletion, one-shot metadata exposes terminal/session-open proof, SDK-exported interactive sessions return terminal proof from `close_session()`, and MCP stdio EOF teardown now uses that same SDK close path.
- No replay executes `[REDACTED]` placeholders, verifier-failed traces, or stale browser fingerprints when the current fingerprint is known. **Status:** H8 marks redacted traces, failed traces, verifier-failed traces, and required-but-unverified traces `replay_safe=0`; `has_replay()` / `get_replay_plan()` filter them out and can require `trace_fingerprint_hash` to match the current page fingerprint. `TraceVerifier` can promote evidence-backed extraction/API/MCP/static-data traces plus browser URL-change, visible-text-change, and passed-postcondition traces under strict replay verification, and `run()` still falls back to live planning if a legacy redacted replay plan is encountered.
- No benchmark result table accepts dry-run rows as competitive evidence.

## 7. Harness and Auto-Connect

`hydra-connect` should evolve from config writer to setup broker:

- `hydra-connect detect`: find installed harnesses, active config paths, user/project scope, venv Python, and existing MCP entries. **Status:** implemented as a stdlib-only detection report with JSON/text output, `--home` / `--cwd` overrides, per-harness config path/existence/scope, MCP server-name discovery, and Hydra-installed detection for Codex, shared `.mcp.json` harnesses, Gemini/Antigravity, OpenCode, and OpenClaw's supported JSON/JSON5 subset. OpenClaw ambiguity is reported in the row instead of crashing detection.
- `hydra-connect verify <harness>`: spawn configured MCP command, run `initialize`, `tools/list`, `prompts/list`, `prompts/get hydra_execute_web_task`, required static tool checks, and report remediation. **Status:** implemented as a bounded stdio smoke test with JSON/text output and config/home/cwd/name/timeout overrides. It proves the configured command starts, speaks MCP JSON-RPC, returns a tool list, exposes `navigate` plus `hydra_execute`, and advertises HYDRA workflow prompts so harnesses do not need a pasted instruction block. `--execute-smoke` starts a local OpenAPI fixture by default, calls `hydra_execute`, and verifies Hydra completes through the API-first route without launching a browser; callers can override the smoke target/goal for safe local fixtures. `--session-smoke` starts a local ordinary HTML fixture with no destination MCP/OpenAPI surface, calls `navigate`, requires `notifications/tools/list_changed` and `notifications/resources/list_changed`, calls `tools/list`, `resources/list`, `resources/read hydra://session/current/tools`, and `resources/subscribe hydra://session/current/tools`, verifies new synthesized page tools and read-only MCP session/tool-catalog resources appeared, proves resource subscriptions are accepted, and calls the read-only `extract_page_content` dynamic tool to prove the listed tools are callable. `--realtime-smoke` calls `logging/setLevel`, invokes `hydra_execute` with a request-scoped progress token, and requires progress, Hydra phase progress, redaction-safe context logs, and final tool response ordering, proving stdio harnesses can observe long-running Hydra work and SDK lifecycle checkpoints in real time. The JSON report records `phase_progress_received`, `phase_progress_before_response`, `context_log_received`, `context_log_before_response`, and sampled `phase_messages`; the session-smoke block records resource notification, resource count, resource-read status, and resource-subscribe status. Failed verification now returns/prints concrete remediation for missing config, malformed config, missing Hydra server entries, missing launch commands, unlaunchable/stale commands, protocol/tool-list/prompt failures, missing required tools, hydra_execute smoke failures, live MCP session smoke failures, and realtime MCP streaming failures. Remaining work is external harness-level smoke runs outside the Python test harness.
- Add `--python`, `--command`, `--arg`, `--scope`, `--backup`, and `--use-native-cli`. **Status:** implemented. `install` supports `--python`, `--command`, repeated `--arg`, `--backup`, scoped config selection for known user/project/agent paths, and `--use-native-cli` for writing the installed `hydra-mcp` console script instead of `python -m hydra_aci.mcp_server`.
- Atomic writes with backups; no placeholder paths such as `<agentId>`. **Status:** config writes now use atomic replacement and optional non-clobbering `.bak` backups. OpenClaw no longer emits placeholder defaults: it discovers a single existing agent, creates `~/.openclaw/agents/hydra_aci/agent.json` when none exists, and fails with explicit `--config` examples when multiple agents exist.
- Separate Google Antigravity MCP harness docs from the speculative `AntiGravityAdapter`.
- Add smoke tests for Codex, Claude Code, Gemini CLI, OpenCode, and one VS Code-style JSON MCP client.

MCP server work:

- Align inbound and outbound MCP protocol version strategy. **Status:** implemented. Hydra defaults to MCP `2025-11-25`, keeps `2025-06-18`, `2025-03-26`, and `2024-11-05` as supported client versions, negotiates `initialize` responses through `RealtimeMCPEngine` / `MCPAdapter`, sends the shared default from `hydra-connect verify`, echoes `MCP-Protocol-Version` from the HTTP transport, rejects unsupported session protocol headers, and uses the same shared default for outbound Streamable HTTP MCP destination calls until the destination server returns its negotiated version.
- Maintain `RealtimeMCPEngine` as the single MCP behavior layer. **Status:** initial engine implemented. It processes JSON-RPC requests independent of transport, exposes static `navigate` / `hydra_execute`, static HYDRA workflow prompts through `prompts/list` / `prompts/get`, synthesizes ordinary website tools after SDK navigation, fingerprints the visible tool and resource catalogs, tracks subscribed resource content fingerprints, increments revision events only when catalogs change, returns ordered responses plus `notifications/tools/list_changed`, `notifications/resources/list_changed`, and subscribed `notifications/resources/updated`, exposes read-only JSON resources through `resources/list` / `resources/read`, accepts `resources/subscribe` / `resources/unsubscribe` for existing resource URIs, emits request-scoped `notifications/progress` for `params._meta.progressToken`, emits redaction-safe `notifications/message` after `logging/setLevel`, streams redaction-safe SDK context checkpoints for `hydra_execute`, and owns in-flight `notifications/cancelled` request cancellation so long-running tool calls can be observed and stopped without tearing down the whole server. Stdio now streams yielded engine messages, and HTTP reuses the same stream for event-stream-only requests.
- Add cancellation/progress/logging support where clients support it. **Status:** cancellation, request-scoped progress, opt-in MCP logging, and SDK phase progress are implemented in the engine; stdio and HTTP event-stream-only POSTs can flush progress/log messages before the final result, and `hydra-connect verify --realtime-smoke` now reports whether phase progress and context logs arrived before the final response. Remaining work: external harness proof of phase-progress rendering plus longer-running stream lifecycle and backpressure policy.
- Add HTTP transport after stdio is stable. **Status:** initial local HTTP transport implemented in `hydra_aci.mcp_http_server`. It reuses `RealtimeMCPEngine`, isolates each live HTTP MCP session in its own runtime, shares one server-owned async loop runner across those runtimes, accepts JSON-RPC POST at `/mcp`, returns `202 Accepted` for one-way client messages, emits buffered response SSE when a request yields ordered response plus notification messages, streams live response SSE for event-stream-only POSTs, rejects non-loopback browser Origins by default, returns `Mcp-Session-Id` from `initialize`, routes later POST requests with that header back to the same isolated Hydra runtime, supports `DELETE /mcp` for session teardown, exposes bounded GET SSE replay of catalog notifications using `catalog:<revision>` event ids and `Last-Event-ID`, preserves a no-header legacy runtime for simple local clients, and ships the `hydra-mcp-http` console script. Remaining work: full bidirectional server-initiated workflow messages beyond catalog/progress notifications, long-running stream lifecycle/backpressure policy, and harness-specific URL config automation where clients support HTTP MCP.
- Document exactly which MCP lifecycle methods are supported.

## 8. Benchmark Proof Layer

### Tier 0: Hygiene

- Truth-sync `README.md`, `docs/comparison.md`, `benchmarks/README.md`, and `docs/benchmarks/methodology.md`.
- Fix the local runner/import split: one result schema, one task model, one adapter registry.
- Fix pass@k: it means at least one success in k independent attempts. **Status:** local suite `_summarize_attempts()` keeps the row success as pass@1 while appending standard `pass@k` notes for any success within k attempts.
- Make dry-run output impossible to confuse with competitive results. **Status:** dry-run reports now carry `mode: "dry_run"`, `dry_run: true`, `competitive_evidence: false` at payload/run JSON levels, plus visible Markdown warnings.
- Add raw evidence packages for reproducible live claims. **Status:** each local-suite invocation now gets a `suite_run_id` and writes `benchmarks/results/<suite_run_id>/summary.json`, `attempts.jsonl`, `environment.json`, `llm-config.txt`, and `pip-freeze.txt`. Secret-like env values are recorded only as SET/UNSET. Dry-run packages are still marked non-competitive.
- Add a live-readiness gate before category-leader claims. **Status:** local suite payloads now include top-level `requested_suite`, `effective_suite`, and `live_readiness`. The gate blocks competitive interpretation when the run is dry, `k < 3`, Hydra or required baselines are missing, adapters only return `not_available`, adapters fail tasks, adapter task counts are incomplete, or the requested `local-13` target suite is not selected. `--suite local-13` now runs the 13-task registry in dry-run mode; the current live local matrix has Hydra at 12/12 eligible passes with T4 `skipped_no_llm`, Playwright+H5 stealth at 9/9 applicable passes, and blockers narrowed to `k < 3` plus unavailable `browser_use`. The BrowserUseAdapter now reports whether that means missing package/Agent import or missing model key. Live competitive readiness still requires browser-use and k-run evidence with raw logs.
- Repair refapp crawl-count docs and result schema mismatch. **Status:** refapp crawl count is truth-synced to 3 reachable pages, product pages expose scrape links/metadata, and local-13 drift/docs/extract fixtures are documented.

### Tier 1: CI Smoke

Keep the current 5-task reference app as a regression harness:

- T1 API-first product listing.
- T2 scrape/extract price.
- T3 crawl pages.
- T4 LLM form fill, skipped when no LLM key.
- T5 replay/cache.

This suite proves basic health only. It is not the competitive claim engine.

### Tier 2: Hermetic Competitive Suite

Finish the 13-task suite with fixtures, evaluators, and target services:

- Static extraction.
- API discovery.
- Multi-step form.
- Authenticated dashboard.
- Lazy-load SPA.
- Trace replay.
- Cache warmup.
- Layout drift.
- Docs extraction.
- Adapter parity.
- Scrape.
- Extract.
- Crawl.

Implement real adapters:

- Hydra.
- Plain Playwright raw-browser baseline.
- Playwright plus Hydra H5 stealth baseline.
- browser-use.
- Firecrawl.
- Lightpanda.
- Crawl4AI.
- Scrapling.

Mark non-applicable cells as N/A only when the task is outside the system's product category. For category tools such as Firecrawl, compare extraction/crawl honestly rather than penalizing them for full browser workflows they do not claim to solve.

### Tier 3: Published External Benchmarks

Only after Tier 2 is stable:

- Validate WebArena/WebChoreArena with official manifests and dependency pins.
- Verify Hydra's MCP/browser action bridge against the benchmark environment.
- Run stage-gated pilots before full multi-day runs.
- Publish raw JSONL, prompts, versions, config, and logs.

### Tier 4: Stratified Web-Surface Study

For any broad "web usability" claim:

- Preregister 100-200+ task-site pairs across categories.
- Use read-only public tasks for public sites.
- Use hermetic or authorized fixtures for auth/write/challenge tasks.
- Sample by category and complexity, not by convenience.
- Freeze prompts, budgets, versions, and evaluators before runs.
- Publish raw logs and exclusions.

## 9. Statistics

Primary metric:

- Paired pass@1 over eligible task-site pairs.
- Suite-level AI-usable coverage (`passed / eligible_tasks`) and no-browser usable
  coverage (`passed_without_browser / eligible_tasks`). **Status:** implemented
  in the local benchmark harness as per-adapter `web_usability` JSON/Markdown
  fields, with a top-level Hydra-vs-baseline `usability_comparison` block. Dry
  runs and missing baselines are explicitly marked non-competitive.

Secondary metrics:

- pass@3.
- Median latency and IQR, with timeouts counted as full budget.
- Median steps and tool calls.
- Browser-launch avoidance rate.
- API/static-data/MCP route rate.
- Token and dollar cost.
- Secret-leak failures.
- Drift robustness score.
- Replay/cache hit rate.

Reporting:

- Use Wilson or Jeffreys intervals for success rates.
- Use paired bootstrap intervals for Hydra minus baseline.
- Use McNemar exact test for paired success claims.
- Report macro-average by category and micro-average overall.
- Preserve failures and unavailable competitor rows.

Sellable statistic format:

> Baseline agentic web stack completed A% of preregistered tasks. Hydra completed B%, while avoiding browser launch on C% of successful tasks and reducing median steps by D%.

Avoid:

- "Hydra makes X% of the worldwide web usable" until the sample design supports that inference.
- "Hydra beats Lightpanda" as a raw runtime claim.
- "Hydra beats Firecrawl" outside extraction/crawl tasks.
- Any stealth or challenge claim without authorized live logs.

## 10. Implementation Order

### Phase 0: Truth and Safety

1. Fix benchmark/docs mismatch.
2. Fix pass@k, dry-run labeling, and suite-level AI-usability coverage/lift metrics. **Status:** implemented and covered by benchmark truthfulness tests; remaining work is competitive suite breadth, live adapter coverage, stratified sampling, confidence intervals, and raw-log publication, not dry-run/metric semantics.
3. Redact/drop H3 raw `post_data` before archive. **Status:** implemented for H3 endpoint exposure/archive metadata by retaining `request_body_schema` and replacing raw `post_data` with `[REDACTED]`.
4. Add tests for no secrets in trace/archive/benchmark results. **Status:** implemented across SDK/archive/H3/logging surfaces and benchmark JSON/Markdown outputs, including legacy result `action_log` / `error_message` redaction.

### Phase 1: One HYDRA Runtime

1. Introduce `HydraExecutionContext`. **Status:** implemented for `execute()`, `run()`, `export_dynamic_tools()`, and `navigate()` result metadata.
2. Route `execute()`, `run()`, MCP `navigate`, and dynamic tools through one Kernel-owned lifecycle. **Status:** SDK public routes, `run()`, SDK/MCP navigation, ActionExecutor dynamic tool calls, SDK utility sessions, and H8 background crawl now share context metadata or governed browser navigation; interactive exports remain intentionally open until caller closes the session. MCP behavior now runs through a shared `RealtimeMCPEngine` before stdio framing, so future Streamable HTTP/SSE transports can reuse the same live catalog and notification semantics.
3. Add FSM assertions across API-first, cache, browser, replay, and teardown paths. **Status:** terminal metadata and transition tests cover cache-hit, API-first success, API-first fallback, browser one-shot, `run()`, SDK interactive close, and MCP stdio EOF teardown paths; cache hits now disclose `drift_unchecked` unless a fresh fingerprint is provided, and replay archive rows distinguish actual success, replay safety, verifier status, and browser trace fingerprint. The built-in verifier covers inspectable read/API/static-data evidence plus URL-change, bounded visible-text-hash, and passed-postcondition evidence for browser actions, and browser-backed replay lookup can require the current fingerprint; page-derived H4 tools now carry source/capability/confidence/hashed-identity metadata, safe text-entry tools get generated selector/value postconditions, selectable controls with known state get selector/checked-state postconditions, disclosure-style controls with known state get selector/expanded-state postconditions, and links with known targets get hash-only URL postconditions, while broader verifier generation and graded replay-drift proof across more route types remain open.
4. Add H7 pre/post action checkpoint. **Status:** implemented in `ActionExecutor` for browser actions with typed `challenge_events` telemetry for clear, paused, resolved, and blocked outcomes.
5. Force all active browser navigation/inputs through H5. **Status:** browser navigation/input actions now mark H5 enforcement in context, delegate to Head 5 primitives, and fail closed when H5 is unavailable. SDK and H8 direct `page.goto()` call sites have been replaced by the shared `ActionExecutor` `navigate` action; production `page.goto()` is centralized in Head 5. Browser launch also records a redaction-safe H5 fingerprint consistency report for auditability.

### Phase 2: Structured-First Expansion

1. Expand app-data discovery beyond Next/Nuxt/JSON-LD.
2. Improve OpenAPI/GraphQL/MCP argument binding and auth handoff. **Status:** API-first binding now handles empty-arg tools, quoted strings/identifiers, named numeric path/query/body fields, arrays, enum choices, bearer `Authorization` headers, OpenAPI/Swagger `apiKey` header/query/cookie security schemes, OpenAPI HTTP bearer/basic security schemes, Swagger 2 basic auth, OAuth2/OpenID Connect bearer-token handoff from caller-provided credentials loaded through H6, required nested JSON object bodies, generated nested OpenAPI object/array/composed request schemas, `allOf`-merged object schemas, root and property-level `oneOf` / `anyOf` object branches, typed GraphQL scalar/list/enum/input-object variables, safe OpenAPI/Swagger defaults, preserved examples metadata, H6 same-session cookies, Streamable HTTP MCP calls, and explicit auth-required fallback metadata for unsupported protected APIs. Remaining work: OAuth-style negotiation/consent, other unsupported security schemes, and live auth handoff benchmarks.
3. Promote scrape/crawl/extract/map into fully documented public APIs.
4. Add route-selection telemetry and fallback reasons.

### Phase 3: Auto-Connect Broker

1. Add `detect`. **Status:** implemented and covered by harness broker/CLI tests.
2. Add `verify`.
3. Add safe config backups and native CLI paths.
4. Add harness smoke tests and docs cleanup.

### Phase 4: Competitive Benchmark

1. Consolidate benchmark runner/schema.
2. Finish hermetic target services and fixtures.
3. Implement competitor adapters. **Status:** the local suite runner now registers `browser_use`, raw `playwright`, `playwright_stealth`, `crawl4ai`, `scrapling`, `firecrawl`, and `lightpanda` alongside `hydra`. Hydra's local-13 adapter covers replay/cache, drift, docs, adapter parity, scrape, structured extract, and crawl paths; T10 now isolates parity from replay-cache state and backfills cached API-tool payloads before comparing against scrape output. BrowserUseAdapter is dep/key-guarded, accepts Browser Use's own `BROWSER_USE_API_KEY` / `ChatBrowserUse` path as well as direct provider keys, and supports both current beta and legacy `Agent` imports; it returns structured `not_available` rows until the dependency and key are configured. Raw Playwright and Playwright+H5 stealth cover local-13 applicable browser/extraction/crawl rows when Chromium is installed; the stealth contact-form path now waits for the deterministic submission marker after H5 biometric click, avoiding page-content navigation races. Crawl4AI, Scrapling, Firecrawl, and Lightpanda are dep/config-guarded, cover their applicable local-13 drift/docs/scrape/extract/crawl rows, and mark non-category interactive or Hydra-only rows `n_a` rather than false failures; Firecrawl uses `/v1/scrape`, `/v1/crawl`, and `/v1/extract` through stdlib REST. Remaining work: browser-use live setup, Skyvern/AgentQL/Stagehand, live raw-log k-runs, and per-category confidence intervals.
4. Run preregistered pilot with raw logs.
5. Generate benchmark report with confidence intervals.

### Phase 5: Public Proof

1. Run Tier 2 full suite.
2. Run WebArena/WebChoreArena once bridge is validated.
3. Run stratified task-site study if pursuing a broad web-usability claim.
4. Publish only evidence-backed claims.

## 11. Open-Source Launch Bar

Do not position Hydra as "better than category leaders" until:

- Full unit suite passes.
- Local smoke suite passes with real run artifacts.
- At least one competitor adapter per category has real results.
- H3/H6/H8 redaction gates are tested.
- Docs match implemented surfaces.
- The benchmark report cites raw logs and run IDs.
- Known category mismatches are stated plainly.

Hydra can still launch open source before every benchmark is complete, but the launch copy should separate architecture promise from measured proof.
