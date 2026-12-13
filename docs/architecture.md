# Hydra Architecture

> Canonical technical overview — intended for engineers reading the system for the first time.
> Author: Suraj Kuncham ([@Suraj1235](https://github.com/Suraj1235)) · License: AGPL-3.0-only
> Repo: [github.com/Suraj1235/hydra-aci-dev](https://github.com/Suraj1235/hydra-aci-dev)
>
> **This overview dates from 2026-07-14.** The current, code-verified reference, including measured
> architecture graphs, the run lifecycle, the runtime state machine and the roadmap, is
> **[MASTERGUIDE.md](../MASTERGUIDE.md)**. Where the two disagree, the master guide is current.

---

## 1. The ACI Thesis

**ACI — Agent–Computer Interface** is the inverse of MCP. Where MCP (Model Context Protocol) asks the *destination* to expose tools that agents can call, Hydra takes the opposite stance: it synthesizes typed, callable tools *from* any live website, whether or not the site has ever heard of AI agents. ACI is the layer that lets an agent operate the web as a structured API surface — read the accessibility tree, discover hidden JSON endpoints, and call the result as first-class tools — with zero cooperation from the website operator.

The practical implication is scope. MCP and purpose-built APIs cover the websites that have opted in — a small, curated slice of the internet. The other 99% of the web — legacy SaaS, internal tools, government portals, niche marketplaces — will never ship an MCP server. Hydra's thesis is that **the web doesn't need to be rebuilt for agents; agents need to read the web**. Rather than waiting for every site to become agent-friendly, Hydra compiles the live DOM and discovered API contracts into a set of typed tool descriptors an LLM can call on the first request.

The one-liner: **"Compile any website into typed, callable tools for any LLM — in one line."** A caller passes a URL and a natural-language goal; Hydra's pipeline scouts protocols, captures the accessibility tree, infers hidden APIs, emits tool descriptors, routes execution, and returns a structured result — all within a single `sdk.execute()` call, backed by a persistent knowledge archive so subsequent calls to the same domain are dramatically cheaper.

---

## 2. Architecture Diagrams

### ASCII Overview

```
┌──────────────────────────────────────────────────────────────────────────┐
│                           DRIVE SURFACES                                 │
│  ┌─────────────────┐  ┌──────────────────────┐  ┌───────────────────┐  │
│  │   Python SDK    │  │  MCP stdio server    │  │  WS JSON-RPC      │  │
│  │  sdk.execute()  │  │  (MCP-native agents) │  │  daemon           │  │
│  └────────┬────────┘  └──────────┬───────────┘  └────────┬──────────┘  │
│           └──────────────────────┴──────────────────────┘               │
│                                  │                                       │
│                         ┌────────▼────────┐                             │
│                         │     KERNEL      │                             │
│                         │  FSM + Sessions │                             │
│                         │  TTL manager    │                             │
│                         └────────┬────────┘                             │
│                                  │  6-stage pipeline                    │
│      ┌───────────────────────────▼──────────────────────────────────┐  │
│      │  scout → check_cache → launch → compile → match_and_execute  │  │
│      │  → archive_and_teardown                                       │  │
│      └───┬──────────────────────────────────────────────────────────┘  │
│          │                                                               │
│   ┌──────▼──────────────────────────────────────────────────┐          │
│   │                    THE 8 HEADS                           │          │
│   │                                                          │          │
│   │  H1 Protocol Scout    H2 AXTree Compiler                 │          │
│   │  H3 Network Sniffer   H4 Schema Engine                   │  ←──────┤ Enclave
│   │  H5 Camouflage        H6 Security Vault                  │  (Playwright
│   │  H7 HITL Router       H8 Knowledge Archive               │   + CDP)  │
│   └──────────────────────────────────────┬───────────────────┘          │
│                                          │                               │
│                              ┌───────────▼──────────┐                  │
│                              │  KNOWLEDGE ARCHIVE   │                  │
│                              │  SQLite per-domain   │                  │
│                              │  cache + replay log  │                  │
│                              └──────────────────────┘                  │
│                                                                          │
│   ┌──────────────────────────────────────────────────────────────────┐  │
│   │        ADAPTER LAYER (canonical capability translators)           │  │
│   │  MCP · OpenAI · Anthropic · Gemini · Bedrock · LangChain         │  │
│   │  CrewAI · AutoGen · OpenClaw · Hermes · KimiClaw · AntiGravity   │  │
│   └──────────────────────────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────────────────┘
```

### Mermaid (GitHub rendering)

```mermaid
flowchart TD
    subgraph SURFACES["Drive Surfaces"]
        SDK["Python SDK\nsdk.execute()"]
        MCP_S["MCP stdio server"]
        WS["WebSocket JSON-RPC\ndaemon"]
    end

    subgraph KERNEL["Kernel (FSM)"]
        FSM["State machine\ninit → discovering → ingesting\n→ executing → teardown"]
        TTL["Session TTL manager"]
    end

    subgraph PIPELINE["6-Stage Pipeline"]
        P1["1 scout"]
        P2["2 check_cache"]
        P3["3 launch"]
        P4["4 compile"]
        P5["5 match_and_execute"]
        P6["6 archive_and_teardown"]
        P1 --> P2 --> P3 --> P4 --> P5 --> P6
    end

    subgraph HEADS["The 8 Heads"]
        H1["H1 Protocol Scout"]
        H2["H2 AXTree Compiler"]
        H3["H3 Network Sniffer"]
        H4["H4 Schema Engine"]
        H5["H5 Camouflage"]
        H6["H6 Security Vault"]
        H7["H7 HITL Router"]
        H8["H8 Knowledge Archive"]
    end

    ENCLAVE["Enclave\n(Playwright + CDP)"]
    ARCHIVE["Knowledge Archive\nSQLite — per-domain cache\n+ execution replay log"]

    subgraph ADAPTERS["Adapter Layer (canonical capability translators)"]
        AD["MCP · OpenAI · Anthropic · Gemini · Bedrock\nLangChain · CrewAI · AutoGen · OpenClaw\nHermes · KimiClaw · AntiGravity"]
    end

    SDK & MCP_S & WS --> KERNEL
    KERNEL --> PIPELINE
    PIPELINE --> HEADS
    HEADS <--> ENCLAVE
    H8 --> ARCHIVE
    HEADS --> ADAPTERS
```

Kernel FSM generated from `hydra_aci.kernel.VALID_TRANSITIONS`:

<!-- HYDRA_KERNEL_FSM_START -->
```mermaid
stateDiagram-v2
    [*] --> init
    discovering --> executing
    discovering --> ingesting
    discovering --> teardown
    executing --> discovering
    executing --> teardown
    ingesting --> executing
    ingesting --> teardown
    init --> discovering
    init --> teardown
    teardown --> [*]
```
<!-- HYDRA_KERNEL_FSM_END -->

---

## 2.1 Adapter Layer

Adapters are transport translators over the canonical Web Capability IR. Each
class-based adapter exposes `from_capabilities(capabilities)` and converts the
same capability catalog into its native tool format: MCP `inputSchema`, OpenAI
function tools, Anthropic tool-use definitions, Gemini function declarations,
Bedrock tool specs, AutoGen/CrewAI tool specs, OpenClaw function tools, and the
experimental Hermes/KimiClaw/AntiGravity shapes. LangChain exposes a
module-level `from_capabilities()` helper for dependency-light inspection plus
`get_dynamic_tools(session_id, sdk)` for native `StructuredTool` instances when
`langchain-core` is installed.

`BaseAdapter.capabilities_to_tool_descriptors()` is the shared redaction-safe
bridge. It preserves names, descriptions, JSON schemas, capability ids,
source-head/source-type provenance, side-effect class, confidence, verifier,
fallback chain, and redaction policy while dropping raw headers, cookies,
request bodies, and URL query strings. Legacy `format_tools(session_id)` methods
remain compatibility wrappers and prefer `session["capabilities"]` when present.

## 3. Execution Pipeline

`sdk.execute(url, goal, **kwargs)` drives all six stages in order. Each stage either short-circuits to a cached result or advances the Kernel FSM to the next state.

`execute()`, `run()`, `export_dynamic_tools()`, `navigate()`, and dynamic tool calls carry a `HydraExecutionContext` through cache, API-first, replay, browser fallback, dynamic action execution, archive, and teardown. SDK responses expose a redaction-safe `execution_context` block with `route_selected`, `fallback_reason`, `browser_launched`, `head_checkpoints`, `route_history`, `challenge_events`, `fingerprint_report`, `terminal`, `kernel_state`, and `session_open`; the raw goal and target are not echoed in this metadata. Browser action tools dispatched through `ActionExecutor` mark H5 enforcement and run H7 challenge checks before and after the action. H5 launch paths attach a per-session fingerprint report containing the profile id, backend, script coverage, and derived synthetic browser values without exposing the raw session seed. H7 appends typed challenge events for clear checkpoints, detected pauses, resolved resumes, and blocked outcomes. Active navigation/input primitives (`navigate`, `click`, `type`, `id_click`, `select_option`, `press_key`, `hover`, and `scroll`) now delegate to Head 5 primitives and fail closed when H5 is unavailable instead of issuing raw page navigation or input. SDK launch, `run()`, `navigate()`, short-lived utility sessions, and H8 background crawl all dispatch browser navigation through this `ActionExecutor` path. Browser tools can opt into postcondition checks for selector existence/absence and value/text assertions; ActionExecutor records bounded postcondition evidence without raw selector text or raw values and fails closed when a declared postcondition is not met. One-shot `execute()`, API-first, cache-hit, browser, and `run()` paths now expose terminal teardown metadata; `run()` also advances the Kernel FSM through `discovering`, `ingesting`, `executing`, and `teardown`. Exported interactive sessions intentionally remain non-terminal while live, and `close_session()` now advances them to Kernel teardown before returning terminal context metadata. MCP stdio teardown delegates to this same SDK close path instead of deleting Kernel sessions directly. H8 now stores verifier status and browser-backed trace fingerprints, can force unverified traces to audit-only when replay verification is required, and filters replay lookup by the current page fingerprint when one is available. Remaining Phase 1 runtime work is graded replay-drift proof across more route types and deterministic verifier coverage across task categories.

Hydra operational logs have a shared event contract layered on top of the
existing JSON formatter. `hydra_aci.structured_logging.log_hydra_event()` requires
`head`, `op`, `session_id`, `outcome`, `duration_ms`, optional `capability_id`,
and `redacted=true`; it rejects empty contract fields and negative durations
before emission. Any extra metadata is still recursively scrubbed by
`StructuredJsonFormatter`, so the same shape can feed H8 event storage and MCP
session-inspection resources without leaking headers, cookies, tokens, vault
keys, or typed credentials.

S7-G cross-head contracts are executable through
`hydra_aci.contracts.validate_head_pair_contract()`. The current contract suite
pins the required H1->H4, H2->H4, H3->H4, H5->H3, H7->Kernel, H8->SDK, and
H6->executor boundaries for shape, source ownership, Kernel-owned FSM evidence,
bounded memory summaries, domain-locked signing, and canary-secret redaction.
This is a test/diagnostic layer, not a ninth head and not a runtime router.

S7-G chaos expectations are captured in `hydra_aci.chaos`. The scenario registry
covers H1 timeout, H3 partial capture, H5 browser crash mid-probe, H6 decrypt
failure, H7 false-positive challenge, H8 storage full, partial network
responses, and robots policy changes mid-session. Each scenario declares a
fallback reason, graceful-degradation outcome, terminal flag, and required
Kernel FSM transition, and tests assert those transitions are legal according
to `VALID_TRANSITIONS`.

| # | Stage | Role |
|---|-------|------|
| 1 | **scout** | Probes the target URL for machine-readable API surfaces (OpenAPI/Swagger, AI-plugin manifests, `llms.txt` references, root `Link` / HTML spec advertisements, GraphQL, MCP manifests, embedded app data, sitemap, robots.txt). If a structured surface is found, Head 1 synthesizes stub tools immediately, reducing or skipping the need for DOM compilation. |
| 2 | **check_cache** | Queries the Knowledge Archive (Head 8) for a stored profile of this domain. A no-browser cache hit reuses the archived tool set, canonical capability catalog, and route plan when present, and is labeled `drift_unchecked`; Hydra does not pretend to validate drift by comparing the cached fingerprint to itself. Live drift validation only runs when a fresh fingerprint/AXTree is available from a browser compile or background crawl. |
| 3 | **launch** | Starts a browser context inside the Enclave. Backend selection order: browserbase (when API key set) → lightpanda (CDP, requires `lightpanda_url`) → cdp (arbitrary endpoint) → patchright/camoufox (optional, when package installed) → Chromium (default). Head 5 (Camouflage) applies baseline human-like timing from the first navigation; per-session fingerprint evasion scripts are injected into the browser context at launch and summarized in a redaction-safe fingerprint report. Head 6 injects stored credentials directly into the target page fields — secret values never enter the LLM context window, SDK traces, or replay archives. |
| 4 | **compile** | Head 2 captures the live accessibility tree (three-tier: Playwright native aria_snapshot → CDP `Accessibility.getFullAXTree` with timeout guard → stub fallback) and emits a SHA-256 structural fingerprint. Head 3 observes XHR/fetch traffic to infer hidden JSON API schemas via multi-sample accumulation. Head 4 then merges both sources into JIT tool descriptors (one per actionable element, capped at 100 tools), plus built-in utilities: `js_eval`, `scroll`, `extract`, `semantic_extract`, `visual_mark`. |
| 5 | **match_and_execute** | The LLM (via the active adapter) selects a tool from the compiled descriptor set. The Kernel dispatches the call into the Enclave; Head 5 applies human-like pacing to all input events. If Head 7 detects a challenge (CAPTCHA, MFA, 3DS), it routes to the configured resolution path — human-in-the-loop by default. |
| 6 | **archive_and_teardown** | Head 8 persists the AXTree profile, tool set, API schemas, canonical capability catalog, structured-first route plan, and redacted execution trace to the SQLite archive. The fingerprint is stored for drift detection on the next visit. The Enclave is torn down, cookies are discarded, and the Kernel FSM transitions to `teardown`. |

---

## 4. The 8 Heads

### Summary Table

| Head | Name | Role | Key Dependency |
|------|------|------|----------------|
| H1 | Protocol Scout | Discovers machine-readable API and embedded app-data surfaces | `httpx`, OpenAPI/GraphQL parsers |
| H2 | AXTree Compiler | Three-tier tree capture (aria_snapshot / CDP / stub); prose Markdown renderer; SHA-256 fingerprint | Playwright, CDP; `pyyaml` optional (aria_snapshot parsing) |
| H3 | Network Sniffer | Infers hidden JSON API schemas from XHR/fetch traffic; multi-sample accumulation | Playwright request interception |
| H4 | Schema Engine | Builds JIT tool descriptors from AXTree + APIs | H1, H2, H3 outputs |
| H5 | Camouflage | Human-like navigation/input pacing; per-session fingerprint evasion (canvas/WebGL/AudioContext/WebRTC); redaction-safe fingerprint consistency report; optional patchright/camoufox backends | Playwright navigation/input API; `patchright`/`camoufox` optional |
| H6 | Security Vault | AES-256-GCM credential store; scrypt KDF; key-id/versioning; key rotation; optional OS keychain | `cryptography`, stdlib `hashlib.scrypt`; `keyring` optional |
| H7 | HITL Router | Detects reCAPTCHA v2/v3, hCaptcha, Turnstile, MFA/OTP, 3DS; correct token injection | Playwright DOM events; external resolvers gated |
| H8 | Knowledge Archive | SQLite profiles; graded Jaccard drift detection; trace replay (`get_replay_plan`); ANN index acceleration | `sqlite3`, `sentence-transformers` optional; `faiss`/`sqlite_vec`/`sqlite_vss` optional |

---

### H1 — Protocol Scout

**Role:** Before touching the DOM, H1 probes for machine-readable API contracts and embedded app-data payloads. It checks well-known paths for OpenAPI/Swagger specs, including `/.well-known/openapi.json`, `/.well-known/openapi.yaml`, `/.well-known/swagger.json`, `/api/openapi.yaml`, and `/swagger/v1/swagger.json`, destination MCP manifests at `/.well-known/mcp/server.json` and `/.well-known/mcp.json`, plus AI-plugin manifests, `llms.txt` / `llms-full.txt` structured references, root `Link` / HTML spec advertisements, GraphQL introspection, framework hydration/cache payloads, and reads `robots.txt` / sitemaps. Any spec or supported structured payload found is immediately translated into stub tool descriptors; the compiler heads (H2-H4) then fill in gaps the spec doesn't cover.

Scout fetches are governed by `HydraConfig`: `scout_timeout_seconds` bounds each probe, `scout_max_concurrent` sizes the discovery semaphore, and `scout_max_retries` retries transient failures before marking a probe false. The SDK passes its shared config into H1, so MCP, SDK, and harness entrypoints get the same deterministic discovery budget instead of hardcoded network behavior.

Structured discovery failures are explicit. When a well-known OpenAPI path, Swagger UI reference, root/HTML/`llms.txt` advertised structured reference, AI-plugin manifest, or MCP-like manifest is malformed, unsupported, missing a required URL, or fetched but not actually machine-readable, H1 appends a bounded `discovery_reports` entry with `source`, `status`, and `reason`. Reports never include response bodies or raw schema payloads; they exist so route selection and harness logs can explain fallback instead of treating absence of tools as a mystery.

AI-plugin manifests at `/.well-known/ai-plugin.json` are followed automatically when their `api.type` is OpenAPI and `api.url` points to a spec. H1 resolves relative spec URLs, fetches the OpenAPI document, and feeds it through the same typed tool generator used for direct OpenAPI discovery. This covers older plugin-style integrations without requiring the user to manually copy an OpenAPI URL into Hydra.

Root-page advertisements now get the same follow-through. When `/` exposes an HTTP `Link` header or HTML `<link>` reference with structured rel tokens such as `describedby`, `service-desc`, `mcp`, `ai-plugin`, `openapi`, or `swagger`, H1 deduplicates and fetches the advertised document, accepts JSON or YAML OpenAPI/Swagger specs, AI-plugin manifests that point to OpenAPI specs, and HTTP-callable MCP manifests, and emits callable API/MCP tools. Relative MCP tool endpoints advertised from another origin resolve against the manifest document's origin, not the original page. Human-readable `service-doc` pages are ignored unless they parse as machine-readable structured surfaces.

`llms.txt` advertisements are handled as another bounded structured-source hint. H1 probes `/llms.txt` and `/llms-full.txt`, extracts Markdown/plain URLs that look like OpenAPI/Swagger/API-docs/MCP/AI-plugin surfaces, deduplicates them, and feeds them into the same advertised structured-reference fetch path. Ordinary documentation links are ignored in this stage so the scout remains an API/MCP-first discovery layer rather than a general crawler.

Sitemap discovery feeds higher-level data workflows. H1 reads `Sitemap:` hints
from `robots.txt`, falls back to `/sitemap.xml`, parses regular `urlset` files
and one-level `sitemapindex` children with bounded output, and returns parsed
page URLs as `sitemap_urls`. `sdk.map()` consumes those URLs as a no-browser URL
inventory, while `sdk.crawl()` uses them as depth-0 BFS seeds before falling
back to on-page link expansion.

Embedded app data is treated as a read/query surface between explicit APIs and DOM fallback. The root HTML scan recognizes Next.js `__NEXT_DATA__`, Next/React Flight chunks, Next build manifests, Nuxt `__NUXT_DATA__` / `window.__NUXT__`, Remix `window.__remixContext`, SvelteKit `data-sveltekit-fetched` JSON scripts, Astro island props, Apollo/Relay client caches, tRPC state, route manifests, and `application/ld+json` scripts. H1 redacts secret-looking keys, bounds payload depth/list/string size, parses shallow JSON-string payloads where frameworks wrap response bodies, and emits local `static_data_query` tools. The Action Executor can return the bounded payload, resolve a dotted path, or search keys/scalar values without launching a browser.

GraphQL introspection now produces two classes of tools. `graphql_query` remains as a raw-query escape hatch. Per-field query/mutation tools expose GraphQL arguments as normal JSON Schema properties and carry `meta.graphql_operation`; scalar, list, enum, and input-object arguments are represented as typed parameters so the SDK can bind variables from a natural-language goal. For object-returning fields, H1 records up to eight scalar subfields as `selection_fields`. The Action Executor turns ordinary arguments into a GraphQL POST payload with `query` and `variables`, including a valid scalar selection set when needed. This keeps GraphQL usable from harnesses that expect typed tool calls rather than hand-written GraphQL strings.

For destination-side MCP-like manifests at `/.well-known/mcp/server.json`, `/.well-known/mcp.json`, or advertised through root/HTML/`llms.txt` structured references, H1 parses HTTP-callable `tools`, `endpoints`, or `actions` entries when the manifest provides a `url`, `path`, `endpoint`, or manifest-level call endpoint. Direct HTTP entries become normal `api_call` JIT tools with preserved input schemas and `meta.mcp_manifest = true`. If a manifest exposes tool schemas plus a Streamable HTTP MCP transport endpoint, H1 emits `mcp_call` tools instead, preserves the advertised protocol version in tool metadata, and the Action Executor performs the MCP JSON-RPC `initialize` / `notifications/initialized` / `tools/call` sequence over HTTP. Classic MCP-over-SSE manifests also become `mcp_call` tools: the executor opens the SSE stream, consumes the advertised message endpoint, posts JSON-RPC requests to that endpoint, and reads `initialize` / `tools/call` responses from the stream. Goal-matching `mcp_call` tools participate in the API-first fast path, so MCP tools can satisfy a request without launching a browser when their required arguments are empty or can be bound from the goal. Native stdio and WebSocket-only transports remain detection-only; H1 records `discovery_reports` entries with `reason=unsupported_transport` instead of misclassifying transport URLs as ordinary APIs.

OpenAPI/Swagger tools also carry replay metadata in `meta`: `path_params`, `query_params`, `header_params`, `cookie_params`, and `body_params`. The generator respects the first OpenAPI `servers` entry, including default server variables such as `{version}`, before joining operation paths. Tool schemas preserve non-secret `default`, `example`, and `examples` metadata plus nested JSON Schema structure for objects, arrays, root `allOf` request bodies, root `oneOf` / `anyOf` polymorphic bodies, and property-level `allOf` / `oneOf` / `anyOf` branches. For root polymorphic bodies, H1 exposes a synthetic `body` parameter and marks `meta.body_root_param`; the Action Executor unwraps that parameter so the real HTTP JSON body is the selected branch object, not a wrapper object. H1 also reads OpenAPI 3.x `components.securitySchemes` and Swagger 2.x `securityDefinitions` for supported `apiKey` schemes in header, query, and cookie locations, OpenAPI HTTP bearer/basic schemes, Swagger 2 basic auth, and OAuth2/OpenID Connect schemes that can accept an existing bearer token. It applies operation-level `security` overrides, selects the first satisfiable security-requirement alternative, exposes auth values as required sensitive parameters, and records `meta.sensitive_params` so traces redact even generic external names such as `session`. If a protected operation has only unsupported schemes, H1 records `meta.auth_required=true` and `meta.unsupported_auth_schemes`; the API-first route then falls back before issuing a speculative unauthenticated API call. The Action Executor uses the replay metadata to interpolate URL templates, pass filters as query parameters, set declared headers/cookies, and keep JSON bodies clean. In the API-first path, Hydra now binds deterministic required arguments from the goal, safe schema defaults, or caller-provided credentials that the SDK has loaded through H6 before browser launch, including quoted search/query strings, quoted string identifiers such as SKUs, named numeric path/query/body fields, arrays, enum choices, bearer `Authorization` headers, OpenAPI/Swagger `apiKey` auth fields, generated HTTP bearer/basic `Authorization` fields, OAuth2/OpenID Connect bearer-token handoff, required nested JSON object bodies, `allOf`-merged object schemas, and bindable `oneOf` / `anyOf` object branches; examples remain descriptive metadata and are not silently executed as real arguments. Basic auth can be provided as an existing `Basic ...` header value or as named username/password fields from the goal or credentials, which the SDK converts into a Basic authorization header in memory. Bearer-style fields, including OAuth2/OpenID Connect token fields, and API-key fields can likewise bind from vault-loaded exact names and common aliases without exposing plaintext in the natural-language goal or returned traces. If required values cannot be resolved deterministically, it falls back to browser compilation instead of guessing. When an API tool is executed from an active browser session, the executor asks H6 for the cookies Playwright would send to that API URL and applies them as an internal `Cookie` header unless the tool already supplied one. This makes spec-derived tools directly callable by any adapter, including authenticated same-session calls, instead of relying on a model to infer parameter placement or manually copy session state.

**Inputs:** target URL, HTTP client
**Outputs:** zero or more typed tool stubs, app-data sources, `ProtocolReport`
**Capability output:** `ProtocolScout.compile_capabilities()` emits canonical
IR for H1-owned surfaces including OpenAPI/Swagger, GraphQL, destination MCP,
`llms.txt`-followed structured specs, embedded framework data, JSON-LD, and
sitemap URLs. H1 marks these records with `source_head="H1"` and a precise
`source_type`; URL-bearing identities use hashes and path-only hints rather
than raw query strings.
**Key dependency:** `httpx`, OpenAPI parser, graphql-core

---

### H2 — AXTree Compiler

**Role:** Captures the live browser accessibility tree using a three-tier fallback chain:

1. **`page.accessibility.snapshot()`** — legacy Playwright API. Guarded with `hasattr` so it is skipped cleanly on Playwright 1.47+ where the attribute was removed.
2. **`page.locator('body').aria_snapshot()`** — Playwright ≥ 1.46. Returns a YAML-like accessibility snapshot. Parsed via PyYAML when available; a lightweight line-by-line parser handles simple cases when PyYAML is absent. Either path produces the same internal `{role, name, value, checked, children}` tree structure for controls when that state is present. Falls through to CDP on any failure.
3. **CDP `Accessibility.getFullAXTree`** — wrapped in `asyncio.wait_for` with a configurable timeout (default 15 s) to prevent indefinite hangs. Guarded with `try/finally` to always detach the CDP session.

Native, aria-snapshot, and CDP paths preserve observed checked and expanded state when the source exposes it, allowing H4 to generate deterministic postconditions for selectable and disclosure-style controls.

The pruned tree is serialised in two ways: `to_markdown(fit=True)` emits a compact AXTree outline; `to_prose_markdown()` produces flowing, deduplicated prose Markdown (headings, links, list items, inline `[Role: label]` markers) that resembles Firecrawl/Playwright-MCP output and reduces LLM token burden. InlineTextBox children are collapsed into parent text to prevent duplication; a `_seen_texts` set prevents repeated ancestor content.

The tree is hashed (SHA-256) to produce a structural fingerprint used by the cache and drift-detection logic.

**Inputs:** live Playwright page  
**Outputs:** pruned AXTree (Markdown + JSON), `fingerprint: str`  
**Capability output:** `AXTreeCompiler.compile_capabilities()` emits native H2
IR for initial accessibility-derived surfaces: `html_form` submit candidates,
`html_link` navigation candidates, and `download` links. These records carry
`source_head="H2"`, deterministic identity hashes, and a `content_fingerprint`
that later memory/drift work can reuse without exposing raw URL queries.
**Key dependency:** Playwright `accessibility`, CDP `Accessibility.getFullAXTree`; `pyyaml` optional (aria_snapshot YAML parsing)

---

### H3 — Network Sniffer

**Role:** Registers Playwright request/response interceptors during page load and user-action phases to observe XHR and `fetch` traffic. This head now implements **multi-sample schema accumulation**: each time a `(method, path)` pair is observed, the new request and response schemas are merged with previously seen schemas using a union strategy. Fields present in every sample are treated as required; fields seen in only some samples are marked optional (`"type?"` for scalars, `{"__optional": True, "__schema": ...}` for objects). This mirrors the mitmproxy2swagger/Akto approach of building richer schemas from repeated traffic.

Request-body schemas (POST/PUT/PATCH) are inferred from `post_data`, not from the response body — a previous bug that confused request and response schemas has been corrected. `get_accumulated_schema(method, path)` returns the merged schema, sample count, and the set of required request fields. `get_all_accumulated_schemas()` returns merged schemas for every observed endpoint.

Captured raw request bodies are not exposed through `get_endpoints()` or archived as discovered API metadata. H3 keeps the inferred `request_body_schema` for tool generation and replaces captured `post_data` with `[REDACTED]` before endpoint metadata can leave the head.

Sniffed API tools are now replayable rather than literal copies of the first observed request. Query strings are stripped from `meta.url`, observed query values are stored as `meta.query_defaults`, and query/body fields are tagged with `meta.query_params` and `meta.body_params`. When an agent calls the generated tool, supplied arguments override observed defaults without duplicating stale query strings in the URL. If the call runs during a browser-backed session, H6 can supply the applicable browser cookies for the target API URL at execution time, so same-session authenticated XHR endpoints remain callable without exposing captured Cookie headers in tool metadata.

All sensitive headers (Authorization, Cookie, x-api-key, etc.) are scrubbed with `[SCRUBBED]` at capture time, and raw request bodies are redacted before any endpoint list can leave H3. Credential capture is gated behind `authorized_use=True` in `HydraConfig`.

H3-generated API tools are stamped with `source_head="H3"` and
`source_type="observed_xhr"` before H4 receives them. This keeps browser-observed
network capabilities distinct from H1-discovered published MCP/API/spec
capabilities in the canonical catalog and route planner.

**Inputs:** Playwright page (request/response events)  
**Outputs:** inferred `APISchema` objects per observed endpoint; accumulated multi-sample schemas  
**Key dependency:** Playwright network interception

---

### H4 — Schema Engine

**Role:** The tool-generation hub. Merges the pruned AXTree from H2, stub tools from H1, and inferred API schemas from H3 into a unified set of JIT tool descriptors and a canonical capability catalog. Each descriptor includes a name, natural-language description, typed parameter schema (JSON Schema), and a bound locator or endpoint. Page-derived descriptors carry `source_head`, `source_type`, optional `source_ref`, `capability`, `confidence`, and a redaction-safe `identity` block with hashes for names, placeholders, selectors, and URL targets. H1/H3 structured descriptors are normalized through the same contract: API, MCP-manifest, MCP-transport, observed-XHR, and embedded-app-data tools get source metadata, extraction-vs-remote-mutation capability flags, numeric confidence, and identity hashes for endpoints, tool names, and app-data source names. Executor-required fields such as `meta.url` remain available to Hydra, but the replay/telemetry-oriented `identity` block does not copy raw endpoints, MCP tool names, or embedded payloads.

For non-sensitive text-entry controls, H4 emits selector candidates plus `value_equals` postcondition/verifier metadata when it can derive a safe CSS selector from accessible names or placeholders. For checkbox, radio, and switch controls with observed initial checked state, H4 emits selector candidates plus `checked_equals` postcondition/verifier metadata. For buttons with observed expanded/collapsed state, H4 emits `expanded_equals` postcondition/verifier metadata so disclosure-style controls can be replay-verified without raw selector text in evidence. For links with discovered targets, H4 emits hashed URL postcondition/verifier metadata without copying raw hrefs into descriptors. A 100-tool cap prevents context exhaustion; under tight budgets, H4 ranks by goal relevance first, then safer capability, descriptor confidence, and actionability, while preserving original order on exact ties. H4 also emits five built-in utility tools regardless of site content: `js_eval`, `scroll`, `extract`, `semantic_extract`, `visual_mark`.

`SchemaEngine.compile_capabilities()` turns the compiled descriptor list into
Hydra's canonical Web Capability IR during schema compilation. The SDK now
merges native H1/H2 capability catalogs with this H4 descriptor-derived catalog,
dedupes by stable identity, stores the capability id/name/tool index, and
rebuilds the structured-first route plan on the live Kernel session. `_compile()`
syncs the catalog again after H3 sniffer tools are merged, so observed XHR
endpoints are not invisible until a later SDK/MCP conversion pass.

**Inputs:** `ProtocolReport` (H1), pruned AXTree (H2), `APISchema` list (H3)  
**Outputs:** `List[ToolDescriptor]` (≤ 100 + 5 builtins)  
**Capability output:** canonical Web Capability IR catalog plus route-plan-ready ids
**Key dependency:** H1, H2, H3; JSON Schema generation library

---

### H5 — Camouflage

**Role:** Two distinct layers of bot-detection mitigation:

**Layer 1 — Behavioral pacing (always on):** All active Playwright navigation and input calls are wrapped with human-like timing. Page navigation, mouse movements, keystrokes, selects, hovers, and scroll events all flow through Head 5 before reaching Playwright; mouse movement follows Bézier curves with Perlin-noise jitter, keystrokes are paced to a configurable WPM distribution, and scroll events use organic deceleration curves. The primary goal is reliability (avoiding bot-detection that would break execution) and politeness (not hammering servers with machine-speed input).

**Layer 2 — Fingerprint evasion (in `enclave.py`, applied at context launch):** A set of per-session JavaScript init scripts is injected via `context.add_init_script()`. All derived values are seeded from a per-session integer so they are internally consistent within a session but vary across sessions. The scripts cover:
- **Canvas:** `toDataURL` and `getImageData` patch an XOR noise key (1–5 per channel) into the last few pixels — visually imperceptible but unique per session.
- **WebGL:** vendor and renderer strings spoofed from a pool of real GPU profiles (NVIDIA/Intel/AMD/Apple).
- **AudioContext:** `getFloatFrequencyData` adds a tiny constant noise offset (1e-7 to 9e-7) to each sample.
- **WebRTC:** ICE candidate filter strips STUN servers; only TURN servers (which route through a proxy) are kept, preventing local IP leaks.
- **Navigator hardware:** `hardwareConcurrency` and `deviceMemory` randomised from realistic pools.
- **Screen metrics:** width, height, availWidth, availHeight spoofed from a pool of real resolutions.
- **Plugins / mimeTypes:** Chrome-like plugin list and PDF MIME types.
- **`Function.prototype.toString`:** patched functions return `[native code]` to avoid leaking the patch.

**Layer 3 — Optional patched backends:**  
`browser_backend="patchright"` — when the `patchright` package is installed, the Playwright instance is replaced with Patchright's patched `async_playwright`. Hydra's JS init scripts are NOT injected to avoid double-patching.  
`browser_backend="camoufox"` — when the `camoufox` package is installed, Hydra logs detection but defers to the caller to use `AsyncCamoufox()` directly; falls back to Chromium+scripts. Both backends degrade gracefully to Chromium+scripts when the package is absent.

**Audit surface:** Each `BrowserEnclave` exposes `get_fingerprint_report()`. Kernel sessions store the report as `fingerprint_report`, and SDK execution metadata exposes the same redaction-safe report under `execution_context.fingerprint_report`. The report includes `profile_id`, backend, script counts, coverage booleans, and synthetic derived values such as WebGL vendor/renderer, hardware concurrency, device memory, and screen metrics. It does not expose the raw session seed; canvas and audio noise keys are hashed.

This head reduces (but does not eliminate) bot-detection risk; aggressive evasion features are gated off by default.

**Inputs:** pending Playwright navigation/input event + action parameters; session seed
**Outputs:** executed Playwright navigation/input action (timing-modified); injected fingerprint evasion scripts; redaction-safe fingerprint consistency report
**Key dependency:** Playwright navigation/input API; `patchright` optional (pip install patchright); `camoufox` optional (pip install camoufox)

---

### H6 — Security Vault

**Role:** Stores credentials (passwords, API tokens, session cookies) with a full key-management stack:

**Encryption:** AES-256-GCM with a per-secret random 12-byte nonce. The `cryptography` package is a hard dependency.

**Key derivation:** `SecurityVault.from_passphrase(passphrase)` derives a 256-bit AES key from a human passphrase using stdlib `hashlib.scrypt` (N=16384, r=8, p=1 — RFC 7914 interactive minimum; overridable via `HYDRA_VAULT_SCRYPT_N`). The 32-byte random salt is persisted alongside the vault file and reloaded on subsequent calls. The passphrase is NEVER written to disk.

**Key identity and versioning:** A non-secret HMAC-SHA256 tag (`key_id`) derived from the key is stored in the vault file. On load, if the stored `key_id` does not match the supplied key, `VaultKeyMismatchError` is raised immediately, preventing a confusing `InvalidTag` deep inside a `get_secret` call. A `key_version` counter is stored and incremented on every rotation.

**Key rotation:** `rotate_key(new_key)` re-encrypts every stored secret and the cookie blob under the new key in a single transaction, then atomically updates the vault file and increments `key_version`.

**OS keychain integration (optional):** When `use_keychain=True` and the `keyring` package is installed, the vault key is stored in / loaded from the OS keychain (Windows Credential Locker, macOS Keychain, SecretService on Linux). Degrades gracefully to manual key management when `keyring` is absent — a warning is logged but the vault continues to function.

**Credential injection:** Secrets are decrypted in-process and typed directly into the target page field via Camouflage's `human_type(is_secret=True)` (typed at human pace, displayed as `***` in logs). Fallback path uses `element.evaluate()` to set the field value via DOM. The same H6-loaded values can satisfy API-first auth arguments such as bearer `Authorization`, Basic auth username/password, and OpenAPI/Swagger API keys before a browser is launched. Neither path sends the secret value through LLM prompts, returned trace arguments, or log output. Per-session cookie isolation ensures credentials from one session cannot leak into another. Cookie blobs are also encrypted (AES-256-GCM) before being written to disk; legacy plaintext blobs are detected on load and a migration warning is emitted.

**Credential scope metadata:** `set_secret()` can attach redaction-safe domain, path, tool, session, and expiry metadata. Scoped secrets fail closed when `get_secret()` or browser injection is called without a matching scope, and expired secrets are blocked before decryption. SDK-supplied `execute(..., credentials=...)` values are stored with the active session scope, so the API-first binder and browser injection path can use them inside the same session without making them reusable across unrelated sessions.

**Authenticated structured execution:** `SecurityVault.use_credentials(scope, callback)` creates a Head 6 `RequestSigner` for scoped cookies or headers. The signer can attach internal `Cookie` / `Authorization` / API-key headers for `scrape(authenticated=True)`, `crawl(authenticated=True)`, and `extract(authenticated=True)`, but it does not expose raw credential values to SDK results, traces, tool schemas, MCP messages, or adapter catalogs. Signing is domain/path/tool/session locked through the same `SecretScopeError` checks used by `get_secret()`. Returned data is passed through signer-owned redaction before leaving the SDK boundary.

**API replay cookies:** For browser-backed `api_call` execution, H6 can derive a sanitized `Cookie` header from `page.context.cookies(api_url)` and hand it directly to the Action Executor. The cookie values are not copied into tool schemas, LLM-visible arguments, execution trace arguments, or logs; explicit tool-supplied Cookie headers take precedence.

**Trace redaction:** Before SDK responses or Head 8 archive writes leave the execution boundary, Hydra recursively redacts sensitive fields keyed like `authorization`, `cookie`, `token`, `secret`, `password`, `api_key`, `apikey`, `x-api-key`, or `vault_key`. The Action Executor still receives the original in-memory arguments and results; only returned traces and persisted replay traces are scrubbed.

**Redaction audit CLI:** `python -m hydra_aci.audit.redaction` scans text artifacts
and SQLite archive text columns for a known canary secret without echoing the
canary in its own output. CI can point it at logs, trace folders, capability
catalog exports, benchmark artifacts, and `--archive-db hydra_archive.db`; exit
code `1` marks either a canary leak or an unreadable scan target.

**Inputs:** credential write/read requests, Playwright page + element handles  
**Outputs:** page field populated with credential; zero plaintext exposure to LLM  
**Key dependency:** `cryptography` (AES-256-GCM), stdlib `hashlib.scrypt`; `keyring` optional (pip install keyring)

---

### H7 — HITL Router

**Role:** Monitors the active page for challenge signals. Detection covers:
- **reCAPTCHA v2:** multiple iframe and widget selectors (`iframe[src*="recaptcha"]`, `.g-recaptcha`, `[data-sitekey]`).
- **reCAPTCHA v3:** detects the injected script tag (`script[src*="recaptcha/api.js"]` or `enterprise.js`) — no visible widget.
- **hCaptcha:** iframe and widget selectors.
- **Cloudflare Turnstile:** container selectors and `data-cf-turnstile` attribute.
- **MFA / OTP:** input field selectors by name, id, autocomplete, and placeholder.
- **3D Secure:** iframe name/src patterns.

When a challenge is detected, H7 routes to a resolution path. The **default path is human-in-the-loop**: execution pauses and the operator is prompted via stdin. For MFA challenges, the entered code is injected into the detected OTP input field via `page.fill()`.

Every ActionExecutor-dispatched browser action runs H7 before and after the action. The execution context records an append-only `challenge_events` stream: clear checkpoints use `event="challenge_checkpoint"` and `outcome="clear"`; detected challenges use `event="challenge_detected"` and `outcome="paused"`; resolution attempts use `event="challenge_resolution"` with `outcome="resolved"` or `outcome="blocked"`, plus `challenge_type`, `resolver`, `resolved`, and `elapsed_ms`. This gives SDK, MCP, and harness clients trace-visible pause/resume/block telemetry without exposing secrets or relying on terminal logs.

**Automated solving (gated):** CapSolver and 2Captcha integrations are available when `HYDRA_AUTHORIZED_USE=1` and the domain is in the allowlist. Token injection uses `page.evaluate()` with the token passed as a Playwright argument (the second positional parameter), not string-interpolated into the JS source — this prevents the token from breaking out of the intended expression regardless of its content. reCAPTCHA v2 token injection iterates `Object.values(___grecaptcha_cfg.clients)` recursively, calling any `callback`/`successCallback`/`verifyCallback` found — not just `clients[0]`. Cloudflare Turnstile injection sets `cf-turnstile-response` and calls the widget's `data-callback` function if named in the DOM. These are fixes over a previous implementation that had incorrect injection logic.

**Inputs:** Playwright DOM events, page screenshots  
**Outputs:** resolution signal (human-resolved or escalated); optionally automated (gated)  
**Key dependency:** Playwright DOM events; CapSolver/2Captcha SDKs (optional, gated); `httpx` for solver API calls

---

### H8 — Knowledge Archive

**Role:** Provides the persistent memory layer. After execution, H8 writes a per-domain profile to a local SQLite database: the pruned AXTree, compiled tool set, discovered API schemas, canonical capability catalog, structured-first route plan, and a redacted execution trace. Trace rows record actual execution success separately from replay eligibility.

**Capability, probe, and web memory:** H8 stores the capability catalog, route
plan, and browser-as-probe memory beside the older `jit_tools`/API profile. The
probe memory records the last direct-capability set, browser-action fallback
set, compact `probe_summary`, and lower-level `probe_result`, so cache-backed
`export_dynamic_tools()`, `mount()`, and `probe()` can preserve the same
direct-tool-vs-browser-fallback view across warm starts. H8 also now has
first-class tables and APIs for auth-flow shapes, verifier-backed workflows,
crawl maps, per-capability drift fingerprints, and stale-id-to-current-id maps.
Those records are redaction-checked before persistence, exposed through
`sdk.memory` plus MCP `hydra_memory`, and hydrated into live SDK sessions as
`h8_memory` / `h8_memory_summary` during mount. Capability sync writes
deterministic drift fingerprints into H8 — including a `dom_path_hash`
component sourced from H2's positional `tree_path` identity so a control that
moves in the tree without changing its schema is still detected as drift —
and cache hits compare cached capability shapes against those fingerprints
before accepting a warm catalog.

**Live consumption (§7-C):** stored H8 memory now does work on remount, not
just informs it. `HydraSDK._maybe_replay_auth_pattern` (via the new
`hydra_aci/auth_replay.py` orchestrator) replays a stored login-flow *shape*
against the currently compiled form when credentials and a matching
`h8_auth_patterns` record are both present, routing password-role fields
through H6's `inject_secret` and never handling plaintext itself.
`HydraSDK._verified_workflow_capabilities` turns stored `h8_verified_workflows`
into pseudo-capabilities ranked ahead of every other source in the route
planner (`_route_priority`'s `"verified_workflow"` bucket), and
`_replay_verified_workflow` dispatches a matched workflow's steps by
resolving each one through `archive.current_capability_id` first, so a
workflow survives underlying capability drift. `_sync_session_capabilities`
now calls `archive.map_capability_id` when it detects true in-place drift on
an id it already fingerprinted, and `call_tool` resolves a stale id through
that map before failing a lookup — drift detection now rotates and remaps
ids end to end, not just flags a cache as stale.

**Cache and drift detection:** On subsequent requests, `check_cache` queries H8 first. If Hydra has not launched a browser, the cache hit is explicitly labeled as archive reuse with `drift_unchecked`; this avoids the false proof pattern of passing the cached fingerprint back into the drift detector. When a fresh page fingerprint is available, drift comparison uses a two-path strategy: (1) fast-path — if the SHA-256 fingerprint matches exactly, no drift (no Jaccard computation needed); (2) graded-path — if hashes differ but a new AXTree is provided, Jaccard similarity between the sets of `role|name|placeholder` node signatures determines whether the change exceeds a configurable `tolerance` threshold (default 0.9). A similarity ≥ tolerance is treated as a minor change (not drift), preventing irrelevant attribute changes from fully invalidating the cache.

**Trace replay:** `has_replay(domain)` is a cheap O(1) existence check over traces where `success=1`, `replay_safe=1`, and `verification_status` is neither `failed` nor `unverified`. When a current page fingerprint is supplied, `has_replay(domain, current_fingerprint=...)` and `get_replay_plan(..., current_fingerprint=...)` also require the stored `trace_fingerprint_hash` to match, excluding stale or legacy unfingerprinted browser traces from replay. `get_replay_plan(domain, goal, min_similarity=0.6)` fetches only replay-safe successful traces for the domain, scores each against the current goal using sentence-transformer cosine similarity (when the model is loaded), or token-overlap Jaccard similarity as a stdlib fallback, and returns the `action_sequence` of the highest-scoring trace if it meets `min_similarity`. Successful traces that contain redacted args/results are retained for audit but marked `replay_safe=0`, so they cannot become future replay plans. Traces can also be marked `verified=True` / `False`, or written with `require_verification=True`; failed or required-but-missing verification forces `replay_safe=0`. The SDK's deterministic `TraceVerifier` can pass traces with inspectable evidence from extraction, static app data, API/MCP responses, semantic extraction hits, screenshots/PDF paths, visual marker maps, or browser-action `post_action_evidence` showing a real URL change, bounded visible-text hash change, or passed postcondition checks. Visible text is hashed and length-counted, not stored raw. Postcondition evidence is similarly bounded: selectors are hashed/length-counted, typed values are represented by lengths only, checked states are represented as booleans or `mixed`, expanded states are represented as booleans, URL targets are represented by hashes/lengths, and declared failures make the action fail closed. Pure action-only traces remain `unverified` until an observable URL/text/postcondition or explicit verifier supplies proof. If a legacy replay plan contains `[REDACTED]` in its arguments, the SDK treats that as replay drift and falls back to live planning rather than sending a placeholder secret to the destination.

**Verifier coverage:** `TraceVerifier.coverage()` exposes the S7-G verifier
proof surface as redaction-safe JSON: covered heads, covered capability sources,
covered operations, explicit uncovered operation classes, target ratio, and
whether the current verifier metadata meets that target. It is intentionally a
coverage report over deterministic evidence classes, not a claim that every live
site workflow is replayable.

**ANN acceleration (optional):** Vector search can be accelerated by optional index packages. Priority order: `faiss` (flat-L2 on normalised vectors, equivalent to cosine distance) → `sqlite_vec` → `sqlite_vss` → brute-force numpy cosine (always available when numpy is present). All paths fall back gracefully when a dependency is absent; the public API is unchanged.

**Retention:** `prune()` deletes site profiles older than a configurable TTL (default 7 days) and trims execution traces to the most recent N per domain (default 500). An internal throttle prevents the prune from running more than once per hour on high-frequency write paths; the background crawl loop bypasses the throttle to act as a reliable sweeper.

**Inputs:** `ArchiveWriteRequest` (post-execution); domain URL (lookup)  
**Outputs:** cached `DomainProfile` or miss; semantic `ToolSearchResult`; replay plan or None  
**Key dependency:** `sqlite3`; `sentence-transformers` optional; `faiss` optional (pip install faiss-cpu); `sqlite_vec`/`sqlite_vss` optional

---

## 5. Kernel, Enclave, and Drive Surfaces

### Kernel

The Kernel is a **finite-state machine** with five states:

```
init → discovering → ingesting → executing → teardown
```

It owns session lifecycle: creates a session ID, enforces TTL (sessions expire and tear down automatically), and sequences the six pipeline stages in response to calls from any drive surface. All three drive surfaces speak to the same Kernel instance, so a session started over WebSocket JSON-RPC can be inspected or cancelled via the Python SDK.

### Enclave

The Enclave is the isolated browser runtime. It supports multiple backends (see H5, section above). With the default Chromium backend, it is a Playwright `BrowserContext` with per-session cookie storage and per-session fingerprint-evasion scripts injected at context creation via `context.add_init_script()`. H5 (Camouflage), H6 (Security Vault), and H3 (Network Sniffer) all attach to the Enclave. The Enclave is created at stage 3 (`launch`) and destroyed at stage 6 (`archive_and_teardown`); it is never reused across sessions, ensuring credential and state isolation.

### Drive Surfaces

Hydra now exposes a canonical **web capability IR** between the Heads and every
agent-facing surface. H4 emits capability records for the compiled H1/H2/H3
descriptor set during schema compilation, with stable ids, namespaces, input
schemas, optional output schemas, source types, auth requirements, side-effect
classes, confidence, verifier summaries, fallback chains, and redaction policy.
This is the product contract: SDK, MCP, OpenAI, Anthropic, and future harness
adapters should translate from capabilities rather than rediscovering semantics
from raw DOM or API metadata.

The structured-first route planner ranks capabilities in this order:
destination MCP/API/spec, embedded app data, observed XHR/fetch, static
crawl/extract, browser probe, then browser action. Browser execution remains
available, but it is the governed fallback and discovery substrate, not the
primary reasoning interface.

The SDK now exposes this distinction through `probe(target, goal=...)` and
`mount(..., probe="auto"|"always"|"off")`. Probe uses the same Kernel-owned
mount path as `mount()`, so H5 still governs browser navigation, H6 still owns
credentials, H7 still watches challenges, H3 can observe network calls, and
H4/H8 still own capability catalog emission and memory. The method does not
execute a generated tool. Instead, `hydra_aci/probe.py` consumes the mounted
capability catalog, route plan, H3 endpoint observations, and H7 challenge
events, then returns a redaction-safe `probe_result` with stop reason, stable
H2 route candidates, observed endpoint summaries, `should_continue_browser`,
and a replay trace id derived from target hashes rather than raw URLs. This is
the first explicit browser-as-probe orchestration foundation; the next layer is
to execute stable H2 route candidates through the existing H5/H7-governed
action path and recompile after each bounded observation step.

| Surface | Protocol | Primary consumer |
|---------|----------|-----------------|
| **Python SDK** (`sdk.execute()`) | In-process Python call | Application code, scripts, notebooks |
| **MCP stdio server** | JSON-RPC over stdio (MCP spec) | MCP-native agents (Claude Desktop, etc.) |
| **MCP HTTP server** | JSON-RPC POST plus response SSE over local HTTP | MCP clients that prefer URL-based setup |
| **WebSocket JSON-RPC daemon** | WS + JSON-RPC 2.0 | Remote agents, multi-tenant deployments |

All four surfaces enter the same SDK/Kernel lifecycle; protocol-specific code should be a thin transport shim. MCP is now split into `hydra_aci.mcp_engine.RealtimeMCPEngine`, the `hydra_aci.mcp_server` stdio wrapper, and the `hydra_aci.mcp_http_server` local HTTP wrapper. The engine owns the MCP lifecycle, active Hydra session id, synthesized tool/resource catalog fingerprints, negotiated protocol version, request-scoped progress notifications, redaction-safe SDK phase progress, redaction-safe MCP log notifications, in-flight request cancellation, monotonically increasing catalog revisions, and redaction-safe list-change events. Hydra defaults to MCP `2025-11-25` and negotiates `2025-06-18`, `2025-03-26`, or `2024-11-05` when a client requests one of those supported versions. The stdio server frames JSON-RPC lines and streams each ordered response/notification as the engine yields it, so `notifications/progress` and `notifications/message` can reach stdio harnesses before the final tool result. The HTTP server binds locally by default, validates browser Origin headers, accepts JSON-RPC POST requests at `/mcp`, returns `202 Accepted` for one-way client messages including `notifications/cancelled`, emits/validates `MCP-Protocol-Version`, and uses response SSE when a request yields ordered response plus notification messages. When an HTTP client asks only for `text/event-stream`, the transport consumes the engine's streaming interface and can flush `notifications/progress` before the final tool result for requests that include `params._meta.progressToken`; after `logging/setLevel`, it can also stream `notifications/message` events that contain operational metadata and SDK context checkpoints but not raw tool arguments, page text, targets, goals, credentials, cookies, or tokens. HTTP `initialize` creates an independent runtime and returns `Mcp-Session-Id`; later POST/DELETE requests with that header route to or close the same live Hydra session, so URL-based MCP clients do not share browser/tool-catalog state by accident. Those isolated session runtimes share one server-owned async loop runner instead of creating one loop thread per session. Session GET requests with `Accept: text/event-stream` expose bounded SSE replay of redaction-safe catalog notifications using `catalog:<revision>` event IDs, backed by the engine's revision log.

This is a live MCP facade over unchanged websites, not a dependency on destination-side MCP adoption. The MCP engine is not a ninth head: it is the protocol-facing capability adapter over the Kernel and Heads 1-8, so routing, browser governance, vault handling, verification, and replay remain in their existing ownership boundaries. MCP stdio and MCP HTTP expose static `navigate`, `hydra_execute`, `hydra_mount`, `hydra_probe`, `hydra_refresh`, `hydra_call_tool`, `hydra_inspect_session`, and `hydra_memory` tools before a session exists, so one-shot autonomous execution, no-execution browser probing, long-lived web workspaces, and H8 memory management all work without destination-side MCP. The same engine exposes static MCP prompts for one-shot execution, live session mounting, and current-session inspection; these prompts are harness-facing guidance over the existing tools/resources, not a separate planning layer. `navigate` delegates through the SDK navigation path, preserving FSM transitions, compliance checks, Head 1 protocol scouting, H5-governed browser navigation, and schema compilation. `hydra_mount` is the preferred long-lived product path: it returns the canonical capability catalog and route plan, then clients can call capabilities by id through `hydra_call_tool` or refresh the catalog with `hydra_refresh`. `hydra_probe` uses the same mounted-session machinery but returns the direct capability versus browser fallback split before any generated tool is executed, letting MCP harnesses prefer structured tools after a browser discovery pass. `hydra_memory` exposes redaction-safe H8 memory stats, export, and forget operations for domain memory bundles. Sessions set `include_control_primitives` before schema refresh, so `tools/list` exposes discovered API tools, deterministic controls (`press_key`, `select_option`, `take_screenshot`, `save_pdf`, and related primitives), and page-derived JIT tools after `navigate`. The same engine exposes read-only MCP resources for Hydra capabilities, static tools, the current session, the current tool catalog, the canonical capability catalog, the route plan, per-tool schemas, and tool-catalog events. Session resources summarize targets with origin plus URL/path hashes, lengths, and query parameter names, avoiding raw URL query values, raw page text, credentials, cookies, or secrets. `resources/subscribe` tracks redaction-safe content fingerprints for existing resources and emits `notifications/resources/updated` when later Hydra work changes subscribed resource content; unsubscribe removes that watch without touching the underlying session. When the visible tool or resource catalog changes, the engine records a revision event and emits `notifications/tools/list_changed` and/or `notifications/resources/list_changed`; clients that do not react to notifications can safely poll `tools/list` and `resources/list` after each action.

Hydra also has an upstream **MCP App Bridge** for pre-existing MCP apps. This bridge is not a ninth head and not a second catalog format. During SDK mount/export, it scans common local MCP config files plus repo-local manifests at `.hydra/mcp-apps.json` and `mcp-apps.json`, ignores Hydra's own MCP entry, starts configured stdio MCP apps long enough to run `initialize` and `tools/list`, converts upstream tools into canonical capabilities with `source_type="mcp_app"`, and merges them into `session["head_capabilities"]` before the normal dedupe, indexing, and route-planning pass. Repo manifests may use `${ENV_VAR}` placeholders; the bridge resolves those from the tester's environment and marks an app unavailable when required variables are missing instead of failing the entire mount. `hydra-connect mcp-apps` exposes the same redaction-safe inspection report for public testers. Calls to namespaced tools such as `github__create_issue` route back through the bridge's stdio JSON-RPC `tools/call`; all other tools continue through the normal Hydra adapter/action path. Secret-looking upstream env vars are retained only for subprocess launch and are redacted in capability metadata, traces, MCP resources, and adapter catalogs. This gives the planner one unified choice set: use an existing MCP app when it is already the highest-structure surface, or synthesize a web capability from the target site when no useful app exists.

---

## 6. Adapter Layer

### Pattern

Each adapter is a thin translation shim that takes Hydra's canonical capability catalog and converts it into the tool/function-calling schema expected by a specific LLM framework. Legacy adapters may still translate H4 `ToolDescriptor` lists directly, but the target contract is the capability IR because it preserves source type, side-effect class, verifier, auth, fallback, and redaction policy across SDK, MCP, and framework surfaces. The adapter also translates the framework's tool-call response back into a Hydra `ActionRequest`. This two-way translation means the 8 Heads and the Kernel are completely framework-agnostic — adding a new LLM target means writing one adapter, nothing else.

A `BaseAdapter` abstract class is planned to formalise the interface and make community adapters straightforward to contribute. [TODO: confirm BaseAdapter API surface in roadmap]

### 8 First-Class Targets + 3 Experimental

The eight first-class adapters below are actively maintained and have been validated against their respective framework schemas:

| # | Adapter | Framework / Provider |
|---|---------|---------------------|
| 1 | `OpenAI` | OpenAI function-calling (`tools` array) |
| 2 | `Anthropic` | Anthropic tool-use (`tools` + `tool_use` blocks) |
| 3 | `Gemini` | Google Gemini function declarations |
| 4 | `Bedrock` | AWS Bedrock converse API tool config |
| 5 | `LangChain` | LangChain `BaseTool` / `StructuredTool` |
| 6 | `CrewAI` | CrewAI `Tool` wrapper |
| 7 | `AutoGen` | AutoGen `FunctionMap` / `register_for_llm` |
| 8 | `MCP` | MCP `tools/list` + `tools/call` |

Three additional adapters exist in the codebase and are **experimental / unverified**. They implement the BaseAdapter interface but have not been validated against a live external target. Do not rely on them in production:

| # | Adapter | Notes |
|---|---------|-------|
| 9 | `Hermes` | Targets the Nous Hermes model tool-call JSON format (not a separate agent framework); schema shape unconfirmed against a live Hermes deployment |
| 10 | `KimiClaw` | Intended for Moonshot AI / Kimi; OpenAI-compatible format with `web_context` extension — schema unconfirmed against live Kimi API |
| 11 | `AntiGravity` | No publicly documented target framework; quarantined as experimental [TODO: confirm or remove if no real target exists] |

---

## 7. What Makes Hydra Different

These are architectural properties, not benchmarked superiority claims.

- **API-first Scout before DOM fallback.** H1 tries to discover a machine-readable contract (OpenAPI, AI-plugin, GraphQL, MCP) before touching the DOM. When a spec exists, tool quality is higher and execution is faster; the DOM path is a fallback and state bridge, not the primary interface.

- **Three-tier AXTree extraction with prose Markdown output.** H2 tries `aria_snapshot` (Playwright ≥ 1.46) before CDP, with a graceful stub fallback. `to_prose_markdown()` produces deduplicated flowing text that reduces LLM token consumption compared to a raw AXTree outline.

- **Multi-sample API schema inference.** H3 accumulates schemas across repeated observations of the same endpoint, producing richer required/optional field annotations rather than a snapshot from a single call.

- **Persistent fingerprint cache with honest drift labels.** The Knowledge Archive stores a SHA-256 structural fingerprint per domain. No-browser cache hits skip stages 3–4 but are labeled `drift_unchecked`; when a fresh fingerprint/AXTree exists, the drift detector invalidates stale profiles if hash/Jaccard comparison shows meaningful layout change.

- **Execution-trace replay.** `get_replay_plan()` finds the best-matching prior successful, replay-safe trace for a goal using embedding similarity (or Jaccard fallback), returning a ready-to-replay action sequence. Browser-backed replay lookups can be constrained by the current structural fingerprint, reducing stale-page replays while still allowing fingerprintless structured traces when no browser page exists. This reduces re-planning cost for recurring tasks without replaying redacted placeholders or failed/partial runs.

- **Per-session internally consistent fingerprint evasion.** All fingerprint spoofing values (canvas noise, WebGL GPU, AudioContext noise, hardware metrics, screen metrics) are derived from a single per-session seed, ensuring the browser presents a consistent identity within a session while varying across sessions. The active profile is exposed through a redaction-safe H5 fingerprint report without logging the raw seed.

- **scrypt KDF + key-id/versioning + rotation.** H6 derives AES keys from human passphrases using stdlib scrypt; tracks key identity via HMAC-SHA256 to catch wrong-key errors early; supports atomic key rotation without a restart.

- **Framework-agnostic adapter layer.** JIT tool descriptors are an internal representation that no LLM framework knows about. The 8 first-class adapters translate to each framework's native schema, which means the same compiled tool set can be called from a LangChain chain, an AutoGen conversation, an MCP agent, or raw OpenAI function-calling — without changing anything in the pipeline.

---

## 8. Safety and Compliance Posture

Hydra ships with a **default-safe** configuration. Capabilities that carry meaningful risk are either off by default or gated:

| Capability | Default | Gate |
|------------|---------|------|
| Human-like input pacing (H5) | **ON** | Configurable off per-session |
| Fingerprint evasion scripts (H5, enclave) | **ON** (chromium backend) | Skipped when patchright backend is used (to avoid double-patching) |
| Patchright backend (H5) | **OFF** | `browser_backend="patchright"` + `pip install patchright` |
| Camoufox backend (H5) | **OFF** | `browser_backend="camoufox"` + `pip install camoufox`; caller must use `AsyncCamoufox()` directly |
| Automated CAPTCHA solving (H7) | **OFF** | `HYDRA_AUTHORIZED_USE` flag + domain allowlist |
| Automated MFA/TOTP resolution (H7) | **OFF** | `HYDRA_AUTHORIZED_USE` flag + domain allowlist |
| OS keychain for vault key (H6) | **OFF** | `use_keychain=True` + `pip install keyring` |
| ANN index acceleration (H8) | **OFF** | `pip install faiss-cpu` or `sqlite_vec` or `sqlite_vss` |
| Credential capture via network interception (H3) | Being removed | — |

Credential storage (H6) uses AES-256-GCM with per-secret nonces and scrypt KDF; secrets are typed directly into the target page field (via Camouflage human_type or element.evaluate fallback) and never appear in tool parameters, LLM context, or logs.

Users are expected to comply with the terms of service of any site they target. An Acceptable Use Policy (AUP) is part of the 1.0 production-readiness plan. [TODO: confirm AUP document location/reference once published]

Several robustness and security items are being actively hardened toward the 1.0 release; see the production-readiness plan for the current status of each. [TODO: link production-readiness plan once available]

---

*Generated from Hydra Canon v0.x — keep in sync with source when interfaces change.*
