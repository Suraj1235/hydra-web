# Hydra as a Web Capability Compiler

Hydra's core bet is that agents should not operate the web primarily through
human UI. They should receive the most structured machine surface available,
then fall back to browser control only when the site gives no better option.

## Category Positioning

| Category leader | What it is strong at | How Hydra should beat it |
|---|---|---|
| browser-use | Multi-step browser agents over human UI | Compile APIs, MCP, app data, XHR, and DOM affordances into typed tools before asking a model to drive UI actions. |
| Firecrawl | Hosted scrape/crawl/extract APIs | Unify extraction and action: the same mounted session can crawl, extract, call APIs, submit forms, and reuse authenticated browser state. |
| Crawl4AI | Fast LLM-ready crawling and markdown | Add action, auth, replay, and verifier-backed tool catalogs around crawl/extract output instead of returning only content. |
| Lightpanda | Lightweight machine browser runtime | Treat runtime as pluggable. Hydra can use Lightpanda where it is the right engine, while preserving the same capability catalog and MCP/SDK surface. |

## Canonical Capability IR

Every discovered surface is normalized into a web capability record:

- stable `id`
- namespaced `name`
- original `tool_name`
- `input_schema` and optional `output_schema`
- `source_type`
- `auth_required`
- `side_effect`
- `confidence`
- `verifier`
- `fallback_chain`
- `redaction_policy`

This IR is the boundary between Heads 1-8 and agent-facing transports. SDK,
MCP, OpenAI, Anthropic, and harness adapters translate from this catalog instead
of each rediscovering semantics from raw tool descriptors. Adapter
implementations now expose `from_capabilities(capabilities)` for MCP, OpenAI,
Anthropic, Gemini, Bedrock, AutoGen, CrewAI, Hermes, KimiClaw, AntiGravity, and
OpenClaw, while LangChain exposes a module-level `from_capabilities()` helper.

## Structured-First Route Order

Hydra routes in this order:

1. destination MCP, OpenAPI, GraphQL, AI-plugin, `llms.txt`, or other specs
2. embedded app data such as Next/Nuxt/Remix/SvelteKit/Apollo/JSON-LD payloads
3. observed XHR/fetch schemas
4. static scrape/crawl/extract
5. browser probe for hidden app state and network discovery
6. governed browser action through H5/H6/H7

Every fallback should record the reason, such as missing auth, missing required
arguments, low confidence, verifier unavailable, or structured call failure.

## Product Surface

The long-lived MCP path is `hydra_mount`: mount a normal website, inspect
`hydra://session/current/capabilities`, then call capabilities with
`hydra_call_tool`. `hydra_probe` mounts the same kind of session but returns
the direct-tool versus browser-fallback split before executing anything.
`hydra_refresh` re-scouts and updates the catalog, while `hydra_execute`
remains the one-shot path for autonomous tasks.

The SDK mirrors this with `compile`, `mount`, `probe`, `call_tool`, and
`refresh`. `mount(..., probe="auto")` records a browser-as-probe decision when
the catalog is thin, while `probe()` explicitly mounts without executing a
generated tool and returns both the direct-vs-browser split and a lower-level
`probe_result`. The result includes stop reason, stable H2 route candidates,
observed endpoint count, `should_continue_browser`, and a redaction-safe replay
trace id. H8 persists that probe memory beside the capability catalog and route
plan, so a warm-started site can keep a stable direct-tools-first view instead
of making each harness rediscover the split.

The data API (`scrape`, `crawl`, and `extract`) now shares that same auth
boundary. Callers can opt into `authenticated=True`; Head 6 prepares scoped
request credentials through a `RequestSigner`, refuses cross-domain attachment,
and redacts signer-owned values before content leaves the SDK. This is the
first structured-execution step toward beating read-only crawlers on
authenticated web surfaces without making the browser UI loop the primary
interface.

For replay readiness, `TraceVerifier.coverage()` now exposes the deterministic
proof classes Hydra can verify: structured API/MCP/static-data outcomes,
extraction evidence, screenshot/PDF artifacts, visual maps, and browser actions
with URL/text/postcondition evidence. The report also names the uncovered class,
currently unannotated browser action loops, so capability claims can distinguish
typed verifier-backed tools from brittle click/type traces.

Generated capability catalogs should be treated as audit artifacts. The S7-G
redaction audit command, `python -m hydra_aci.audit.redaction`, can scan exported
catalogs alongside logs, traces, benchmark outputs, and the H8 SQLite archive
for a known canary without echoing that canary in its report.

Hydra operation telemetry now has a canonical event helper,
`hydra_aci.structured_logging.log_hydra_event()`. Heads, Kernel paths, MCP event
bridges, and H8 memory writers should emit the same required fields: `head`,
`op`, `session_id`, optional `capability_id`, `outcome`, `duration_ms`, and
`redacted=true`. Caller metadata remains allowed, but it passes through the
same recursive redactor used for traces and catalogs. This gives public users a
stable way to inspect why Hydra selected a direct API, browser probe, browser
fallback, replay, challenge pause, or teardown path.

Cross-head cohesion is now pinned by `hydra_aci.contracts`. The validator is used
by `tests/test_head_pair_contracts.py` to assert shape and redaction across the
required S7-G communication pairs: H1->H4, H2->H4, H3->H4, H5->H3,
H7->Kernel, H8->SDK, and H6->executor. It rejects raw headers, raw URLs,
selectors, unexpected H8 memory payloads, non-FSM challenge evidence, and
unredacted canary values at those boundaries.

Chaos posture is also executable. `hydra_aci.chaos` defines the expected
degradation and Kernel transition for H1 timeout, H3 partial capture, H5 browser
crash mid-probe, H6 decrypt failure, H7 false-positive challenge, H8 storage
full, partial network responses, and robots-changed-mid-session. The suite is
deterministic and diagnostic: it proves the failure taxonomy and FSM movement,
while later live chaos injection can consume the same scenario registry.

## Head Emission Status

- H1 emits native canonical capability IR for discovered structured surfaces:
  OpenAPI/Swagger, GraphQL, `llms.txt`-followed specs, embedded app data
  including JSON-LD, and sitemap URLs.
- H2 emits native canonical capability IR for initial accessibility-derived
  browser surfaces: form submission candidates, stable links, downloadable
  files, and route transitions. The emitted identities hash names and URLs
  instead of copying raw URL queries into catalog metadata.
- H3 emits native canonical capability IR directly for observed XHR/fetch endpoints, including multi-sample schema union and sensitive field detection.
- H4 emits the descriptor-derived canonical catalog for the JIT tool set, and during capability compilation, it queries H8 drift fingerprints to flag drifted capabilities in the metadata.
- H1 queries H8 auth patterns during discovery/compilation to annotate tools with `auth_hint` metadata.
- The SDK capability sync path merges native H1/H2/H3 catalogs with H4 output, dedupes by stable identity, indexes capability ids/names/tool names, and rebuilds the structured-first route plan.
- Framework adapters consume canonical capabilities through a shared redaction-safe `BaseAdapter` bridge; legacy `format_tools(session_id)` paths remain wrappers for compatibility.
- S7-G cross-head contract tests now cover the H1/H2/H3-to-H4 compiler
  boundary, H5-governed observations into H3, H7 challenge events through the
  Kernel FSM, H8 memory summaries into SDK surfaces, and H6 request signing into
  executor-facing artifacts.
- S7-G chaos tests now cover the named failure scenarios with redaction-safe
  reports and Kernel transitions validated against `VALID_TRANSITIONS`.

## What Remains

The current implementation introduces the canonical IR, exposes it through SDK
and MCP, stores the compiled capability catalog plus route plan in H8 profiles
so cache-backed mounts can preserve stable capability IDs, emits native H1/H2
capabilities for the first structured and accessibility-derived surfaces, and
emits the H4 descriptor-derived catalog for the full JIT tool set. H3-observed
XHR/fetch tools are explicitly marked as `observed_xhr` capabilities before
they enter the route planner. The SDK also exposes `probe()` so callers can
intentionally launch a governed browser session for discovery, then inspect the
direct-tools-vs-browser-fallback split before executing anything. The next
architectural steps are:

- broaden native H2 coverage beyond the initial form/link/download surfaces
  into richer route transitions and extraction affordances
- deepen active use of H8 web memory: mounted sessions hydrate auth patterns,
  verified workflows, crawl maps, drift fingerprints, and id maps; cached
  catalogs are checked against H8 capability fingerprints, auth-pattern replay
  and verifier-backed workflow route-planner preference now run live during
  `_compile()`/`mount()`, and drift-triggered capability id rotation is wired
  through `call_tool()` lookup (see `docs/h8-web-memory.md`); the next step is
  browser-as-probe writing crawl maps and observed workflow candidates after H3
  compiles new network capabilities
- deepen browser-as-probe from the current stop-condition foundation into
  automatic observation-to-tool compilation: execute stable route candidates
  through H5/H7, observe network/app state, then prefer generated direct tools
  over continued click/type loops
- use canonical adapter metadata during live harness planning and execution,
  especially for cross-harness inspection, verifier reporting, and route
  fallback explanation
