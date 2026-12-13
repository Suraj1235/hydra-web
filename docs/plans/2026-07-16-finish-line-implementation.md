# Hydra Finish-Line Implementation Plan

> **For Claude Code, Codex, and other implementation agents:** This is the
> authoritative execution plan. Use the executing-plans workflow, implement in
> order, write the failing test first, keep commits small, and do not declare a
> milestone complete without its exit evidence.

**Status:** Rebased on 2026-07-15 around two product outcomes. The previous
22-task historical program is superseded. Existing Hydra architecture is the
foundation; do not rebuild it.

**Goal:** Finish Hydra so a developer or agent can provide a goal, optionally
constrain it to a URL or service, and receive a verified useful result with
minimal setup; then prove Hydra outperforms relevant industry standards through
fair, reproducible benchmarks.

**Architecture:** Keep the existing canonical capability IR, executable
registry, Kernel-owned FSM, structured-first planner, Heads 1-8, MCP facade,
browser-as-probe path, H6 vault, H7 challenge routing, and H8 memory. Add one
cohesive product path above them:

```text
goal + optional target/output/auth constraints
    -> resolve destination(s)
    -> discover/compile capabilities
    -> plan the safest useful route
    -> execute with bounded recovery
    -> verify the requested outcome
    -> return one concise result with provenance
```

This is not a ninth Head. It is the public experience of the existing runtime.
The adaptive access/bypass layer is part of that default experience, not an
optional product mode: whenever browser work is required, H5 automatically
governs runtime selection, fingerprint/TLS compatibility, egress/session state,
response checks, and all navigation/input; H7 detects and resolves challenges;
H6 keeps destination credentials and any optional secret material outside
model-visible state.
The CAPTCHA solver stack itself is mandatory default-path infrastructure. A
normal `run()` must automatically detect, classify, solve, apply, and verify
supported CAPTCHAs without asking the model or developer to select a solver.

### Self-Contained Runtime Boundary

Hydra's normal product path has exactly one external intelligence boundary: the
developer's already configured LLM credential, or an agent harness that supplies
the model on the developer's behalf. Everything needed to reach and operate the
web must be owned and managed by the Hydra runtime.

The default experience must **not** request or require a separate CAPTCHA-solver,
proxy-vendor, remote-browser, stealth-browser, fingerprinting, OCR/vision,
search, scraping, crawling, extraction, or anti-bot-service API key. Hydra must
ship these capabilities as source/runtime components or acquire signed,
versioned, checksum-verified Hydra release assets automatically without creating
another account or credential boundary.

Credentials needed to sign in to a destination website are not Hydra service
dependencies. They remain optional task inputs, are stored and scoped only by
H6, and never enter model-visible state. MFA/WebAuthn may still require the
account owner's participation when it cannot be delegated safely.

Third-party solver, proxy, and remote-browser adapters may remain available for
developers who deliberately configure them for scale, geography, or compatibility,
but they are optional accelerators. Their absence must not fail `doctor`, block
first use, reduce the declared core feature set, or be used to pass Goal 1's
acceptance gates. Every release and benchmark must identify a **Hydra built-in
mode** in which all specialized vendor credentials are absent and egress to
solver-provider APIs is prohibited.

**Tech stack:** Python 3.11-3.13, asyncio, typed dataclasses/Pydantic, JSON
Schema, SQLite, MCP stdio/HTTP, Playwright-compatible runtimes, pytest, Ruff,
mypy, build, and artifact-backed benchmark evidence.

---

## 1. The Only Two Goals

### Goal 1: Goal In, Verified Result Out

The primary product promise is:

```bash
hydra run "Find the cheapest refundable train from Delhi to Jaipur tomorrow"
```

A target is optional:

```bash
hydra run "Find the first product's current price" --target https://example.com
```

The Python and MCP forms must express the same contract:

```python
result = await hydra.run(
    goal="Find the first product's current price",
    target="https://example.com",  # optional
)
```

```json
{
  "name": "hydra_execute",
  "arguments": {
    "goal": "Find the first product's current price",
    "target": "https://example.com"
  }
}
```

When no target is supplied, Hydra must resolve the destination in this order:

1. Current harness or conversation context and an explicitly mounted session.
2. Verified H8 memory and previously compiled site capabilities.
3. Trusted installed MCP applications and configured machine-native services.
4. Goal-derived search/discovery across relevant public destinations.
5. A bounded H5-governed browser probe only when structured discovery cannot
   identify a sufficient route. Runtime, stealth, egress, session, and challenge
   handling are selected automatically and are never delegated to the model.
6. One concise clarification only when ambiguity materially changes the task,
   credentials are missing, or a consequential action requires approval.

The user must not choose between crawler, MCP app, API client, browser, runtime,
or extraction engine. Hydra owns that decision.

**The operator model — AI-first.** Hydra's operator is an autonomous AI agent — driving
Hydra through the SDK, CLI, MCP, or a harness — or a human using the identical contract.
The operator supplies *intent* (a goal, an optional target, optional boundaries) and
nothing about *mechanism*. Hydra owns every internal decision — which Head, capability,
route, runtime, extractor, browser, stealth, session, and challenge strategy to use, and
in what order (the decision spine is defined in §2A.1a) — and returns a result the operator
can trust without re-verifying, because Hydra already verified it against evidence. The
operator is asked to decide only what no mechanism can resolve: a genuine ambiguity, a
first-time credential, or approval of a consequential action. This is what makes Hydra a
substrate for the internet of agents rather than one more tool an agent must learn to
drive — the model states what it wants; Hydra is accountable for how, and for proving it.

### Goal 2: Benchmark-Proven Industry Leadership

Hydra must outperform the strongest relevant systems in their applicable
categories, not through one artificial composite score:

- Tinyfish, browser-use, Stagehand, and comparable agents on general autonomous
  web-task success.
- Firecrawl and Crawl4AI on extraction, crawl, structured accuracy, provenance,
  and authenticated coverage.
- Playwright/stealth baselines on interaction reliability and hostile-site
  compatibility.
- Lightpanda and lightweight paths on startup, memory, and browser cost where
  those runtimes are eligible.
- Conventional MCP setup on time-to-first-use, user interventions, and
  unchanged-site coverage.

No public leadership claim is valid until the matching benchmark lane passes
the evidence gates in this plan.

---

## 2. Existing Foundation: Preserve It

The implementation agent must begin by reading the current code and tests. The
following are foundations, not redesign invitations:

- `hydra_aci/sdk.py`: compile, mount, run, call, refresh, scrape, crawl,
  extract, replay, and memory surfaces.
- `hydra_aci/runtime/orchestrator.py`: the one orchestration path.
- `hydra_aci/runtime/registry.py` and `bindings.py`: canonical public
  descriptors plus private executable bindings.
- `hydra_aci/runtime/fsm.py` and Kernel lifecycle ownership.
- Heads 1-4 for discovery/compilation, H5 for every browser effect and the
  always-available adaptive access/bypass layer, H6 for destination secrets and
  any explicitly configured optional-service secrets, H7 for challenges, and H8
  for verified memory.
- `hydra_aci/mcp_engine.py`, MCP stdio/HTTP, CLI, setup/doctor, harness
  adapters, and the upstream MCP broker.
- The structured-first hierarchy: existing MCP/API/spec, embedded state,
  observed XHR, static data, browser probe, browser action.

Do not create:

- another capability shape;
- another registry;
- another orchestrator;
- a benchmark-only execution path;
- a second vault or browser-governance layer;
- a generic browser agent that bypasses the compiler.

Every change must advance Goal 1, Goal 2, or a blocker that prevents them.

## 2A. Open-Source Component Adoption Blueprint

This section is an implementation contract, not a shopping list. Hydra should
reuse proven open-source machinery where it is stronger than the current local
implementation, but Hydra must remain the product, policy boundary, and runtime.
The finished system must be more robust than the current skeleton: fewer false
successes, fewer unbounded tasks, better platform coverage, deterministic
fallbacks, no new secret paths, and no loss of the structured-first fast path.

### 2A.1 Decision vocabulary and non-negotiable boundaries

Every upstream adoption must be labeled with exactly one primary disposition:

- `KEEP`: the Hydra implementation and public behavior remain authoritative.
- `ADD`: introduce a capability that Hydra does not currently have.
- `WRAP`: call a maintained upstream API behind a Hydra-owned typed adapter.
- `REPLACE_INTERNAL`: replace only the implementation behind an existing Hydra
  contract after shadow and canary proof.
- `ISOLATE`: run a heavy, native, crash-prone, or rapidly changing dependency in
  a bounded worker process rather than the main runtime.
- `DO_NOT_ADOPT`: use the project as a benchmark or design reference only.

The following invariants override every upstream library's preferred usage:

1. The Kernel remains the only owner of session lifecycle, budgets,
   cancellation, retries, and FSM transitions. An upstream agent loop or
   scheduler may never become a second orchestrator.
2. H5 remains the only owner of external browser navigation, clicks, typing,
   scrolling, drag paths, DOM mutation, cookie application, and challenge
   effects. No upstream browser, crawler, solver, or parser may act directly.
3. H6 remains the only owner of destination credentials, OAuth tokens, cookies,
   optional-provider credentials, and transient secret bundles. Upstream code
   receives a just-in-time value only inside the narrow call that needs it and
   may never return, cache, log, or persist that value.
4. H7 owns challenge classification, strategy selection, attempt budgets, and
   post-action verification. A solver output is evidence, never proof that a
   challenge cleared.
5. H8 owns adaptive-selector history, verified workflows, capability freshness,
   drift fingerprints, and cross-run memory. Upstream SQLite files or private
   caches must not become competing memory systems.
6. All external acquisition passes through Hydra's egress/SSRF policy, auth,
   robots/rate-limit policy, provenance, and deadlines. Parsers and document
   engines receive bytes or HTML already acquired by Hydra; they never fetch a
   URL themselves.
7. Upstream objects never cross the public SDK, CLI, MCP, daemon, registry, or
   result boundary. Normalize immediately into Hydra types: `RunRequest`,
   `RunResult`, `CapabilityDescriptor`, `ExecutableCapability`, `FetchResult`,
   `Provenance`, `DestinationCandidate`, `ChallengeDescriptor`,
   `InteractionPlan`, and `SolutionLease`.
8. Capability IDs and semantic fingerprints describe stable behavior and source
   semantics, not the parser, model, browser, or library used underneath. An
   upstream upgrade must not rename tools whose behavior did not change.
9. Heavy modules are lazy. Importing Hydra for a structured API/MCP task must not
   import Playwright, Camoufox, Patchright, NumPy, ONNX Runtime, OpenCV,
   PaddlePaddle, Docling, or Crawl4AI.
10. Shadow execution is side-effect-free. It may compare parsers, selectors,
    plans, protocol frames, or inference over frozen inputs; it may never send a
    second live mutation, consume an authorization code twice, click twice, or
    solve the same live challenge twice.
11. Every new adapter has `off`, `shadow`, and `active` rollout modes, a bounded
    deadline, typed errors, health reporting, deterministic cleanup, and a local
    kill switch. The current implementation remains available for at least one
    stable release after promotion.
12. Worker or dependency failure degrades to the previous eligible Hydra route.
    It must never create a naked browser path, skip verification, or silently
    change a write into a retryable read.

### 2A.1a Canonical routing decision hierarchy (the decision spine)

This subsection fixes, once and for all, *what Hydra uses, in what order, under what
circumstances*. It is the logical spine every task must follow and the reference every
change is checked against. A visual copy ships at `docs/hydra_decision_hierarchy.html`.

**The law.** Resolve the destination, then acquire it by the structured-first precedence
(a browser is the last tier, reached only after every structured tier fails), then run the
bounded loop, then answer only from verified evidence. Every divergence from this order is
a defect.

**Layer 0 — Entry and normalization.** Every public surface normalizes to one
`RunRequest`. Two planes exist: the action plane (`run`, `mount`, `execute` — may loop, may
acquire a browser) and the data plane (`extract`, `scrape`, `crawl`, `map` — browserless
first). If an explicit target is present, skip Layer 1; otherwise resolve one first.

**Layer 1 — Destination resolution (only when no target is given).** The six-step Goal 1
ladder: (1) context/mounted session, (2) verified fresh H8 memory, (3) trusted MCP apps /
machine-native services, (4) goal-derived search/discovery, (5) a bounded H5 browser probe
only when structured discovery cannot identify a sufficient route, (6) one clarification.
Outcomes: a selected URL enters Layer 2; no candidates returns a typed
`blocked`/`target_required`; a clarification stops the run without mounting.

**Layer 2 — Acquisition precedence ("structured before browser").** Once a URL is known,
acquire it by the precedence below, escalating to the next tier only when the current tier
cannot yield a goal-sufficient, verified result. This precedence is a **single shared
substrate**: it governs the data plane (`extract`/`scrape`) and the action plane
(`run`/`mount`/`execute`) identically. A browser (tiers E-F) is acquired only after tiers
A-D fail, and the browser stops the instant a verified structured capability suffices.

| Tier | Method | Escalate to next tier when |
| --- | --- | --- |
| A1 | Known MCP app / installed capability for the target | no capability matches the goal |
| A2 | Spec discovery at the domain (OpenAPI/GraphQL/`.well-known`) via H1 | no usable spec at the domain root |
| A3 | **Direct structured fetch of the literal target URL** (GET it; 2xx + JSON/XML/RSS content-type → parse) | non-2xx, or non-structured body |
| B | Embedded state (inline JSON / framework state in an HTML document) | no goal-sufficient state present |
| C | Observed XHR (H3 sniffer endpoints; requires an already-justified page) | no stable endpoint observed |
| D | Static data (HTML → markdown) | a JS/SPA shell is detected |
| E | Browser probe (bounded H5 probe to discover a route) | a direct capability is promoted, else budget/challenge |
| F | Browser action (full H5-driven interaction) | goal reached at the brink; consequential → pause |

Tiers A3-D are implemented by the fetch-ladder (`data/fetch_ladder.py`
`_from_api`/`_from_static`). That ladder must be reachable from `run`/`mount`/`execute`,
not only from `extract`/`scrape` — an explicit API/JSON target must be tried against A3
before any browser is acquired. Every tier passes through the egress/SSRF, robots,
rate-limit, and provenance gates of invariant 6; a gate failure degrades to the previous
eligible route and never creates a naked browser path (invariant 12).

**Layer 3 — Execution loop.** The ten-step loop contract of Task 4 (preflight; compile
structured before browser; choose one capability/subplan; bounded step; observe;
recompile only on change; evaluate from verified evidence; explicit-reason recovery; stop
on verified/blocker/decision/budget; synthesize the answer only after the outcome
evaluator). Untrusted web content is data, never policy; mutations are idempotency-guarded.

**Layer 4 — Verify and answer.** Success requires an answer backed by verified evidence,
not policy self-completion alone. Terminal outcomes: `verified_success`,
`structured_result`, `policy_reported_done_unverified` (not a success), typed `blocked`
(`target_required` / `no_route` / `robots_denied` / `capability_missing`), `pending_human`,
`needs_auth`, `needs_clarification`, `budget_exhausted`.

**Internal tool-usage pathway — who executes each step.** The layers map onto exact owners,
so a trace is never ambiguous and no step is unowned by default:

| Step | Owner / module | Effect |
| --- | --- | --- |
| Entry, one contract | `sdk.py` · `cli/` · `mcp_server.py`/`mcp_http_server.py` → `RunRequest` | normalize intent |
| Layer 1 resolution | `runtime/target_resolver.py` (+ H8, `mcp_client/`, `runtime/search_backends.py`) | pick a destination |
| Layer 2 A1–A2 | H1 `heads/head1_scout.py` + `mcp_app_bridge.py` | MCP / spec discovery |
| Layer 2 A3, B, D | `data/fetch_ladder.py` (+ `data/content_backends.py`, `data/document_pipeline.py`) | direct fetch → parse, browserless |
| Layer 2 C | H3 `heads/head3_sniffer.py` | observed-XHR endpoints |
| Layer 2 E–F | H5 `heads/head5_camouflage.py` (+ H2 `head2_compiler.py`, H4 `head4_schema.py`) | browser probe / action |
| Layer 3 loop | `runtime/orchestrator.py::_agent_loop` + `llm_policy.py` + `runtime/planner.py` + `action_executor.py` | choose and execute steps |
| Gates (every acquisition) | `egress.py` · `compliance.py` · `authorization.py` · `side_effects.py` | egress/SSRF · robots/rate-limit · trust · side-effect class |
| Secrets | H6 `heads/head6_vault.py` | JIT credentials, never returned/logged |
| Challenges | H7 `heads/head7_router.py` + `challenges/` | detect (real signal only) + strategy + post-verify |
| Memory | H8 `heads/head8_archive.py` | freshness · drift · verified-workflow replay |
| Lifecycle | `kernel.py` + `runtime/fsm.py` | every state transition (`apply_event`) |
| Layer 4 verify / answer | `verifier.py` + `runtime/run_contract.py` (+ `runtime/run_store.py`) | evidence-backed result, progress, resume |

Capabilities are published only as a `CapabilityDescriptor` plus a private binding through
`runtime/registry.py`; the operator and every surface see the canonical IR, never an
upstream library object. This is the concrete meaning of "Hydra owns the mechanism": each
row is a single accountable owner, and no upstream library may act in another owner's lane.

**Three invariants this hierarchy adds to §2A.1 (each closes a class of live defects):**

13. **Unified acquisition substrate.** No target reaches a browser without first passing
    the direct structured-fetch rung (Layer 2, A3). The fetch-ladder is one substrate
    serving both the data plane and the action plane; `run`/`mount` must not use a separate
    discovery mechanism that skips a direct fetch of the target.
14. **Signal-based challenge detection.** H7 detects a challenge only from a real blocking
    signal — a visible and required challenge widget, a known challenge-vendor DOM/script
    signature, or an HTTP 401/403/429 carrying challenge headers — never from the mere
    presence of a field-name substring (e.g. an `input` whose name merely contains
    `token`/`otp`/`mfa`, which matches ordinary CSRF and hidden fields). H7 never runs on a
    browserless/structured path.
15. **READY before action.** A mount must not surface a session as usable until the Kernel
    FSM has reached `READY`. No action and no H7 checkpoint may run before `READY`. The
    browser mount drives `DISCOVER`→`READY` through `Kernel.apply_event` exactly as the
    structured mount does; a session surfaced as "mounted" while the runtime is still
    `CREATED` is a defect.
16. **Single FSM representation, Kernel-mutated.** There is exactly one lifecycle-state
    representation, and only the Kernel mutates it, through `apply_event`. No surface, Head,
    probe, executor, or legacy path calls `transition_state`/`apply_event` directly or keeps a
    second state enum. (The current `LifecycleState`↔legacy `SessionState` split, driven from
    six modules, is the mechanical root of the F-09 desync — see §2A.1b F0.)
17. **Composed data pipeline, single-owner stages.** Acquisition is a pipeline of single-owner
    stages — fetch (egress/robots-gated) → content backend (HTML→markdown, SPA detection) →
    document pipeline → schema validation → provenance. No stage's concern is duplicated inline
    in another; a dedicated stage module is either wired in or removed, never left dead beside
    an inline copy (see §2A.1b D0).

**Current implementation divergences to close.** These are the concrete gaps between this
spine and the code as built; each maps to a fix increment:

| Rule | Divergence in code | Fix |
| --- | --- | --- |
| Layer 2 A3 / invariant 13 | `FetchLadder` is wired only into `extract`/`scrape`; `orchestrator.mount()` uses a domain-root spec scout + H8 cache and falls to a browser when no structured tools are found, so an explicit API/JSON target launches a browser | S8: add the A3 direct-fetch rung to `run`/`mount` before browser fallback |
| Invariant 14 | H7 substring-matches field names and runs a broad "legacy fallback" on every page | S9: signal-based detection; never on a browserless path |
| Invariant 15 | browser-mount can surface a session while the FSM is at `CREATED`; `_execute_browser_navigation` raises a bare `RuntimeError` | S4: drive `DISCOVER`→`READY` on browser-mount; propagate the typed failure shape |
| Layer 2 accept-only-healthy | `_from_api`/`_from_static` gate on content-type but not status | S5: require a 2xx status before accepting a body |
| Egress identity | default identifying User-Agent + 403-retry-structured | S1 (landed) |
| Layer 4 answer | answer synthesized from verified evidence, deterministic | S2 (landed) |

### 2A.1b Structural consolidation backlog (roots behind the live defects)

The live convergence loop fixes symptoms (S1–S9) on the architecture as built. Supervising that
build surfaced the *structural roots* those symptoms grow from — visible directly in the module
graph (`docs/hydra_decision_hierarchy.html`; import graph is 103 modules / 253 edges). They are
named here so they are fixed deliberately, not patched around forever.

**S0 · Orchestration consolidation.** `sdk.py` (~5,200 LOC, the graph's dominant hub, degree 40)
is a de-facto second orchestrator: it imports `HydraOrchestrator` (`sdk.py:58,207`) while the
orchestrator imports `sdk` back (`orchestrator.py:157`) and delegates the real lifecycle work
into the surface's private legacy methods (`self.sdk._mount_legacy/_scout/_check_cache/_launch`,
`orchestrator.py:207-273`). Target: invert the dependency — move mount/scout/launch/discovery
into the runtime spine; `sdk` becomes a thin surface that only calls the orchestrator. The
present state violates §2A.1 invariant 1 ("the Kernel is the only orchestrator; no second one").

**F0 · FSM unification.** The lifecycle FSM is driven from six modules (orchestrator, sdk, probe,
action_executor, kernel, chaos) across two parallel representations — `LifecycleState` (via
`apply_event`) and the legacy `SessionState` (via `transition_state`, `kernel.py:50-63`). Their
desync is the mechanical root of F-09 (a session surfaced as mounted while still `CREATED`).
Target: invariant 16 — one representation, the Kernel the sole mutator.

**D0 · Data-pipeline composition.** `data.content_backends` and `data.document_pipeline` have no
real importers (dead/parallel), while `data.fetch_ladder` reimplements their concern inline
(`_HTMLToMarkdown` L216, `_looks_like_spa` L783, `_structured_text_result` L976). Acquisition is
also reachable only via `sdk`, not the orchestrator run path (the C1 root that S8 patches).
Target: invariant 17 — compose the pipeline from single-owner stages, remove the inline
duplication, and wire acquisition into the run spine. Reinforces §2A.5.

**Cleanup.** `contracts.py` has zero importers (likely superseded by `runtime/run_contract.py`) —
verify and retire/merge. Route + runtime-backend selection is issued inline from `sdk`
(`select_engine` at `sdk.py:1511`; `context.select_route(...)` at `sdk.py:1928,4967,5099`) rather
than through the spine — route it through the orchestrator/Kernel. Reinforces §2A.4.

**Sequencing.** S0/F0/D0 touch the same files the convergence loop edits (sdk, orchestrator,
kernel, fsm, action_executor, fetch_ladder). Plan: complete the live 24/24 first via the symptom
fixes (S1–S9), implementing S8/S4 in an S0-compatible way (the acquisition rung as a
spine-callable function, not more sdk-legacy), then run S0/F0/D0 as the structural phase. Doing
S0 first is cleaner in theory but is the monolithic refactor that must not be allowed to block
the live 24/24.

### 2A.2 Audited current state: do not rebuild what already exists

| Area | Existing Hydra foundation to keep | Exact gap to address |
|---|---|---|
| Browser runtime | `runtime/runtime_selector.py::select_engine` and `enclave.py::BrowserEnclave.start/_connect_cdp` already contain Playwright, Patchright, Camoufox, Lightpanda, CDP, and optional remote-browser branches. | Selection and launch need one adapter contract; some branches start vanilla Playwright before the selected backend, and requested versus effective backend is not always authoritative. |
| H5 effects | `heads/head5_camouflage.py::BiometricCamouflage` already owns navigation, pointer motion, typing, scrolling, challenge application, and egress checks. | Move guarding to browser-context scope, improve locator primitives, add typed challenge gestures, and remove every raw `page.goto` or direct-input escape hatch. |
| Fingerprints | `FingerprintProfile`, `build_stealth_scripts`, config profile pickers, and Camoufox-native fingerprinting already exist. | Independently selected UA, locale, timezone, screen, GPU, headers, and TLS claims can contradict each other; overlapping JS bundles can double-patch a session. |
| Direct HTTP | `action_executor.py::_api_call` already attempts `curl_cffi.requests.AsyncSession` before an HTTPX fallback for eligible calls. | The curl branch must obey a transport-specific `EgressPolicy`, coherent browser family, DNS pinning, redirect re-authorization, and ambiguous-write rules. |
| Probe and H3 | `probe.py` and `heads/head3_sniffer.py` already observe XHR/fetch and compile candidates. | Browser selection can be advisory, network capture is page-scoped, concurrent same-URL requests can pair incorrectly, and probe failures must never swallow FSM errors or publish a legacy capability shape. |
| Data plane | `data/fetch_ladder.py`, `sdk.scrape/crawl/map/extract`, H2 AXTree compilation, provenance, robots, rate limits, and deterministic BFS already work. | Static prose extraction is basic; document ingestion/OCR, adaptive selector memory, fit-markdown, and robust typed download execution are incomplete. |
| MCP | `RealtimeMCPEngine`, `MCPAppBridge`, connection pooling, trust, stdio, HTTP/SSE, dynamic catalogs, and canonical MCP bindings already exist. | Wire framing, lifecycle details, OAuth interoperability, notifications, cancellation, and conformance should use the official SDK without replacing Hydra's engine. |
| OAuth/login | PKCE, discovery, DCR helpers, `LoginOrchestrator`, browser handoff, H5, and H6 storage already exist. | Mature OAuth request/token/refresh validation should replace hand-built mechanics behind the same Hydra interfaces. |
| Challenges | Typed descriptors, provider payloads, provider failover, `SolutionLease`, H5 application, and H7 routing already exist. | The default path is still provider-oriented; local inference, physical gestures, fail-closed detection, challenge-specific blockers, and mandatory same-session verification are missing. |

Do not add a second runtime selector, registry, crawler scheduler, MCP engine,
OAuth token store, vault, challenge FSM, or browser agent. Repair or extend the
exact owners above.

### 2A.3 Pinning, supply chain, and dependency shape

Create the following shared adoption controls before activating any upstream:

- Create `hydra_aci/assets/upstreams.lock.json`. For each source record the
  project, official repository, exact release tag, commit SHA, Python package
  version, wheel/source hash, transitive native dependencies, SPDX license,
  notice path, supported OS/architecture/Python versions, reviewed APIs, and the
  Hydra adapter version tested against it.
- Extend `hydra_aci/assets/manifest.json` for binaries and models with URL,
  mirror, exact byte count, SHA-256, detached signature and key ID, archive file
  allow-list, model opset, input/output names and shapes, preprocessing/decoder
  version, labels, thresholds, CPU/GPU provider, and compatible Hydra versions.
- Create `hydra_aci/runtime/upstreams.py` with a small `UpstreamMode` enum,
  availability/health records, lazy-loader helpers, adapter version reporting,
  and per-component kill switches. It must not become another service locator;
  each owning subsystem still constructs its adapter.
- Resolve packages with `importlib.util.find_spec` only inside the selected
  route. Resolve binary/model assets through the Task 3A asset manager only.
- Never allow an upstream package to download its own browser, model, plugin, or
  data file at runtime. Set offline/local model directories and intercept any
  undeclared egress in tests.
- Put heavy workers in the platform data/runtime directory, not the repository
  or user project. Use `RuntimeLease` for process, socket, temp-file, model, and
  browser cleanup.
- Build clean Windows, macOS, and Linux wheels and asset profiles. If an upstream
  lacks a platform build, mark that adapter ineligible and select the proven
  Hydra fallback; do not fail the product install.
- Upgrade one upstream at a time. Regenerate its frozen-corpus differential
  report, dependency/SBOM report, import/RSS report, secret-egress report, and
  cleanup report before changing the lock.

License and attribution metadata are part of reproducibility and supply-chain
integrity even when capability is the product priority. No unpinned Git branch,
nightly URL, mutable model alias, or ambient user-global binary may satisfy a
release gate.

### 2A.4 Browser, stealth, transport, and probe adoption map

#### Playwright: KEEP the driver, REPLACE_INTERNAL targeting and observation

Use Playwright's maintained APIs rather than more local JavaScript where they
cover the same behavior:

- In `action_executor.py::_click/_type` and H5 locator helpers, attempt
  `get_by_role`, `get_by_label`, `get_by_placeholder`, and strict locator
  actionability first. Preserve H5's adaptive locator as the bounded fallback.
- Install `BrowserContext.route` egress guards before creating the first page so
  popups, frames, and new tabs cannot outrun page-scoped policy. In strict mode,
  block service workers when they prevent authoritative interception.
- Replace H3's URL/method stack pairing with context `request`, `response`,
  `requestfinished`, and `requestfailed` events correlated through the actual
  request object. Normalize immediately into the existing H3 accumulator and
  keep `NetworkSniffer.compile_capabilities` as the compiler.
- Preserve Playwright as the broad-compatibility fallback and test backend. Do
  not expose Playwright pages or locators through the public SDK.

Official primitives: [Playwright locators](https://playwright.dev/python/docs/locators)
and [BrowserContext](https://playwright.dev/python/docs/api/class-browsercontext).

#### Patchright: REPAIR the existing branch, do not add another integration

The optional dependency, bootstrap, and launch branch already exist. Change the
branch behind a shared backend contract:

- Create `hydra_aci/runtime/browser_backends.py` with a private
  `BrowserRuntimeAdapter` protocol returning Hydra-owned browser/context/page
  handles plus a capability report. `BrowserEnclave` remains the public runtime
  facade and lifecycle owner.
- Make the Patchright adapter import `patchright.async_api.async_playwright`
  directly and launch only after selection. It must not start vanilla Playwright
  first and swap drivers later.
- Provide a tested strict profile matching upstream constraints, including a
  persistent context and supported Chromium channel where required. If Hydra
  applies a custom UA/header/headless combination that weakens the profile,
  report the effective mode as degraded instead of claiming stealth.
- Install H5 context guards before first navigation and run the same action,
  cancellation, download, popup, H3, and cleanup contract as Playwright.
- Preserve standard Playwright fallback before the first effect. Never switch
  backend after an ambiguous mutation.

Source: [Patchright Python](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python).

#### Camoufox: REPAIR the existing lifecycle and trust its native identity

The Camoufox branch already uses `AsyncCamoufox`, humanization, proxy/GeoIP, and
main-world support. Keep it, with these constraints:

- Follow the documented `AsyncCamoufox` lifecycle and use the browser/context it
  creates instead of layering a contradictory second fingerprinted context.
- Let Camoufox own its BrowserForge-derived fingerprint, fonts, navigator,
  screen, locale, and native patches. Do not inject Hydra's BrowserForge or
  generic JS fingerprint bundle into the same session.
- Delegate pointer humanization to Camoufox where available but keep the action
  call, deadline, audit record, and cleanup in H5.
- Enable main-world evaluation only for an H5-authorized challenge operation
  that requires it. It is not a general stealth default.
- Pin a tested release/binary pair and keep Patchright/Chromium fallback because
  Camoufox's release surface and browser patches evolve independently.

Sources: [Camoufox Python API](https://camoufox.com/python/) and
[Camoufox repository](https://github.com/daijro/camoufox).

#### BrowserForge: ADD one coherent profile generator for vanilla Chromium only

Use `browserforge.headers.HeaderGenerator`,
`browserforge.fingerprints.FingerprintGenerator`, and `Screen` to replace the
independent random choices in `FingerprintProfile` for eligible vanilla
Playwright/CDP plus direct-HTTP sessions:

1. Add `hydra_aci/runtime/fingerprint_backend.py` and a conversion method that
   produces Hydra's existing `FingerprintProfile`; no BrowserForge type escapes.
2. Generate one profile per session and derive UA, client hints, ordered headers,
   OS/platform, device class, locale, screen, viewport, WebRTC policy, and
   browser family from it.
3. Store only the seed/profile digest needed for within-session consistency;
   redact raw high-entropy values from public diagnostics.
4. Validate `FingerprintProfile.is_internally_consistent()` and add network-side
   assertions that curl/HTTP headers agree with the browser family.
5. Do not use BrowserForge's deprecated Playwright injector as the architecture.
   Keep Hydra's context creation and H5 ownership.
6. Do not apply BrowserForge to Camoufox, which already uses it internally, or to
   Patchright strict mode when custom identity would weaken that backend.

Source: [BrowserForge](https://github.com/daijro/browserforge).

#### curl_cffi: REPAIR the existing direct-call transport

Keep the structured API replay path in `action_executor.py::_api_call`, but move
transport-specific details behind a Hydra-owned egress adapter:

- Add a curl implementation beside HTTPX in the existing egress layer. It must
  perform hostname validation and DNS resolution through Hydra, retain the
  logical hostname for SNI/Host, pin the approved address with
  `CurlOpt.RESOLVE`, and verify the response's primary IP.
- Construct `curl_cffi.requests.AsyncSession` with the browser family selected by
  the session profile, `default_headers=True`, the same proxy/source-IP policy,
  and a bounded total/connect/read timeout. Remove the hard-coded
  `impersonate="chrome"` mismatch.
- Re-authorize every redirect hop. Reject protocol downgrade, private-address
  rebinding, disallowed ports, and host changes not approved by policy.
- Import H6 auth only for the request scope and redact before telemetry. Cookie
  import/export uses the existing session bridge and never serializes secrets to
  canonical IR.
- For safe/idempotent reads, a pre-transmission curl failure may fall back to
  HTTPX. An ambiguous transmission or any mutation must return a typed outcome
  and must never be resent automatically.

Source: [curl_cffi](https://github.com/lexiforest/curl_cffi).

#### Lightpanda: ADD a managed low-cost probe backend, not a product dependency

The CDP hook already exists. Complete it as follows:

- Add a signed local Lightpanda binary profile to the Task 3A asset manager for
  officially supported OS/architectures. Start it as a leased child process on
  loopback with a random port, bounded logs, health timeout, and guaranteed kill.
- Before selection, probe `/json/version` and the exact CDP domains needed by the
  requested route. Record requested/effective backend and supported operations.
- Shadow standard `Accessibility.getFullAXTree` plus available native
  `LP.getMarkdown`, `LP.getSemanticTree`, `LP.getInteractiveElements`, and
  `LP.getStructuredData` observers. Normalize their output into H2/H3 inputs;
  never expose an LP-specific tool shape.
- Initially permit Lightpanda only for read, crawl, rendering, and browser-as-
  probe routes. If a required API or interaction is unsupported, fall back to
  Chromium before the first action while preserving goal state and budget.
- On unsupported platforms or any crash/capability mismatch, mark the adapter
  ineligible for that run. Hydra must still work through Chromium.

Source: [Lightpanda browser](https://github.com/lightpanda-io/browser).

#### mitmproxy: ISOLATE for fixtures and authorized diagnostics only

Do not put a man-in-the-middle proxy in the normal stealth route. It changes TLS
behavior, requires a trusted CA, can break certificate pinning, and creates a
large secret surface. The useful exact pieces are:

- `mitmproxy.io.FlowReader` for importing sanitized HTTP/WebSocket/error flow
  fixtures into H3 compiler tests;
- request/response/error/WebSocket addon hooks for explicitly authorized local
  lab capture; and
- replay archives for testing H3 pairing, redaction, drift, and compilation.

Create `hydra_aci/probe/mitm_flow_adapter.py` only if the fixture importer cannot
fit next to existing H3 archive code. It must accept local files, redact before
normalization, never install a global CA, and remain unavailable in ordinary
external sessions. Source: [mitmproxy addon events](https://docs.mitmproxy.org/stable/api/events.html).

#### Probe V2: REPLACE_INTERNAL unsafe control flow, keep policy and compiler

Refactor `probe.py::run_probe_loop/_perform_navigate/_apply_probe_event` without
creating another orchestrator:

1. Keep `probe_site()` as a pure route-policy decision.
2. Make the loop async and Kernel-owned; eliminate cross-thread page use and
   swallowed transition errors.
3. Require `Kernel.apply_event` for every transition and H5 for every effect.
4. Make selected backend equal effective backend, or record an explicit fallback
   before navigation.
5. Preserve the original side-effect class. An observed idempotent write does not
   become a read merely because it is replayable.
6. Publish only `CapabilityDescriptor` plus the correct private binding through
   `CapabilityRegistry`; remove legacy dict append paths.
7. Stop the browser as soon as an independently verified structured capability
   is sufficient.

### 2A.5 Extraction, crawl, documents, and adaptive parsing map

All components in this subsection consume Hydra-acquired content. They do not
own HTTP, auth, browser sessions, robots, rate limits, crawl queues, provenance,
or public result schemas.

#### Trafilatura: REPLACE_INTERNAL the static prose converter

Wrap `trafilatura.bare_extraction` or `extract` in
`hydra_aci/data/content_backends.py`:

- Feed decoded HTML plus the canonical source URL; disable comments by default,
  enable tables/links when requested, and select balanced/precision/recall mode
  from the scrape contract.
- Map extracted body and metadata into `FetchResult.markdown` and
  `FetchResult.metadata`. Preserve the original `content_html` and Hydra's full-
  page link harvest, because a main-content extractor may intentionally omit
  navigation links needed by crawl.
- Record `method="static"`, `engine="trafilatura"`, source hash, parser version,
  timestamp, and confidence in private provenance diagnostics.
- Keep `_HTMLToMarkdown` as the deterministic fallback for at least one release
  and for malformed/unsupported inputs.
- Shadow on articles, docs, forums, tables, short pages, navigation-heavy pages,
  and multilingual fixtures before promotion.

Source: [Trafilatura core functions](https://trafilatura.readthedocs.io/en/latest/corefunctions.html).

#### Scrapling: ADD adaptive selector relocation, not another fetcher

Use parser-only `Selector`, `css`, `xpath`, adaptive relocation, and
`find_similar` concepts around H2/H5 selector recovery:

- On a verified element, convert tag, stable attributes, accessible semantics,
  parent/grandparent context, nearby text, and DOM depth into a Hydra-owned
  `ElementSignature`. Persist it in H8 by tenant, origin, route pattern, tool ID,
  and page fingerprint.
- On selector failure, run Scrapling similarity over the already captured HTML.
  Return ranked candidates and confidence to H5; Scrapling must never click the
  candidate itself.
- H5 re-locates the candidate in the live page, confirms frame/page/revision and
  actionability, then applies the existing side-effect policy.
- A successful verifier refreshes the H8 signature. A false match lowers trust
  and cannot silently rewrite the canonical selector.
- Never use Scrapling `Fetcher`, `AsyncFetcher`, `DynamicFetcher`,
  `StealthyFetcher`, browser sessions, or its private persistence. Those would
  duplicate FetchLadder, H5, Kernel, and H8.

Sources: [Scrapling selector API](https://scrapling.readthedocs.io/en/latest/api-reference/selector.html)
and [adaptive scraping](https://scrapling.readthedocs.io/en/latest/parsing/adaptive.html).

#### Crawl4AI: WRAP content algorithms, DO_NOT_ADOPT its browser/orchestrator

The useful pieces are `DefaultMarkdownGenerator`, `PruningContentFilter`,
`BM25ContentFilter`, `JsonCssExtractionStrategy`,
`JsonXPathExtractionStrategy`, and its URL/content filter and best-first scoring
concepts:

- Run markdown/content/extraction components in an isolated `content-worker`
  over a `raw:`/in-memory document supplied by FetchLadder.
- Map fit markdown to `FetchResult.markdown`, extracted records to `data`, and
  filter scores/configuration to metadata/provenance.
- Add a Hydra-owned crawl-priority strategy behind `sdk.crawl`; keep sitemap-
  first deterministic BFS as the default and preserve same-host, glob, depth,
  page, concurrency, robots, rate-limit, auth, cancellation, and checkpoint
  semantics.
- Best-first scoring may reorder only unvisited reads. It may not schedule
  browser effects or change public crawl limits.
- Do not use `AsyncWebCrawler`, its browser manager, LLM extraction strategy,
  cache, scheduler, or model provider. Hydra already owns each boundary.
- If importing the content package pulls browser/model stacks into the main
  process, adapt the small algorithm behind a Hydra interface or retain it only
  in the isolated worker.

Sources: [Crawl4AI markdown generation](https://docs.crawl4ai.com/core/markdown-generation/)
and [deep crawling](https://docs.crawl4ai.com/core/deep-crawling/).

#### Docling: ADD the primary typed document-conversion rung

Create `hydra_aci/data/document_pipeline.py` and an isolated `document-worker`:

1. Hydra downloads through FetchLadder/H5, enforces maximum bytes, computes a
   digest, sniffs MIME/magic, and writes a leased local file or in-memory stream.
2. Pass a `DocumentStream(name, BytesIO(content))` to
   `DocumentConverter.convert`; never pass a remote URL or raw auth headers to
   Docling.
3. Configure `allowed_formats`, `PdfFormatOption`, and `PdfPipelineOptions` with
   explicit local model paths, page count, page range, file size, CPU/GPU policy,
   timeout, and remote-service/plugin disablement.
4. Map `document.export_to_markdown()` to `FetchResult.markdown`,
   `document.export_to_dict()` to structured `data`, and tables/layout/status to
   metadata. Attach source digest, pages processed, model hashes, and confidence.
5. On malformed, encrypted, oversized, timed-out, or unsupported documents,
   return a typed rung failure and continue to an eligible existing fallback.
6. Complete H2's currently discovered `download_file` operation by adding a
   governed execution branch in `ActionExecutor.execute`; H5 owns the download
   effect and the resulting bytes enter this same pipeline.

Source: [Docling DocumentConverter](https://docling-project.github.io/docling/reference/document_converter/).

#### PaddleOCR: ISOLATE as a conditional document/image fallback

Use local `PaddleOCR` text detection/recognition and `PPStructureV3` only when
Docling reports a scanned image, low text density, or missing layout/table text:

- Supply local bytes/files only and explicit Hydra-managed model directories.
- Prefer `predict_iter` for bounded memory; map ordered OCR spans, scores,
  bounding boxes, tables, and markdown into the document pipeline's neutral
  result.
- Use an explicit CPU profile everywhere and optional compatible GPU profile.
  Never silently change provider or download models from Paddle's default host.
- Run in a worker with memory/page/time limits and a lazy model singleton. Worker
  crash must not crash the SDK or contaminate another tenant.
- Do not use hosted PaddleOCR clients or require an access token.

Source: [PaddleOCR local quick start](https://www.paddleocr.ai/latest/en/quick_start.html).

#### Browser-use, Stagehand, Firecrawl, and Tinyfish: benchmark, do not embed

These products own broad loops or services that overlap Hydra's strongest
boundaries. They remain category references and pinned competitors, not runtime
dependencies:

- **browser-use:** do not import its `Agent`, browser session, model action loop,
  DOM-state ownership, or click/type planner. Their central abstraction asks a
  model to operate browser state; Hydra's differentiator is compiling typed
  capabilities and leaving UI control as a governed fallback. Reuse only public
  evaluation tasks, failure taxonomies, and frozen DOM/action fixtures through a
  benchmark adapter. A browser-use DOM serializer may be evaluated as a shadow
  observer, but it may replace H2 only if it produces the same canonical IR with
  measurably higher recall and no browser/model ownership.
- **Stagehand:** do not embed its Node service, `act`, `observe`, `extract`, model
  cache, or browser lifecycle. Its operation schemas and public eval fixtures may
  inform cross-surface tests for instruction-to-action, selector stability, and
  extraction, but results must still flow through Hydra's planner, H5, verifier,
  and canonical result.
- **Firecrawl:** do not embed its API server, queue workers, Redis/Postgres state,
  browser fleet, billing/provider integrations, or crawl scheduler. Hydra already
  owns fetch, crawl, auth, provenance, and action/extraction unification. Use a
  pinned self-hosted Firecrawl release as a benchmark adapter and reuse only
  legally distributable public scrape/crawl/extract fixtures. Trafilatura,
  Crawl4AI content algorithms, Docling, and Hydra's own ladder cover the narrow
  reusable pieces without importing a second product backend.
- **Tinyfish:** treat it as an external product baseline only unless a reviewed
  open-source component is published. Do not design an internal adapter around
  undocumented behavior or marketing claims.

The same rule applies to any future whole-stack web agent: first identify a
narrow stateless primitive that improves an existing Hydra owner. If the useful
piece requires adopting its agent loop, registry, browser owner, vault, or result
schema, reject it.

### 2A.6 Goal-only destination discovery and SearXNG reuse

Create `hydra_aci/runtime/search_backends.py` only as a private input to the Task
2 `TargetResolver`. Every backend returns a Hydra `DestinationCandidate` with
canonical URL, title, snippet, source engines, ranks, trust, auth fit, verifier
availability, retrieval time, and provenance digest.

For SearXNG, adopt the result and engine-normalization ideas, not a mandatory
external service:

- Normalize SearXNG main result fields (`url`, `title`, `content`, engine names,
  positions, score) and deduplicate canonical URLs before resolver ranking.
- A deliberately configured self-hosted SearXNG endpoint may be an optional
  backend, called through Hydra egress with a deadline. It is never required.
- For the built-in no-extra-key path, evaluate a pinned minimal local SearXNG
  worker profile only after it passes clean cross-platform installation and
  resource tests. Keep it isolated because its server/engine internals and
  optional cache stack are not Hydra's architecture.
- Until that local profile qualifies, use H8, MCP catalogs, machine-readable
  indexes, sitemaps/feeds, direct public discovery, and H5-governed search as the
  required built-in path. Product readiness may not depend on a public SearXNG
  instance or commercial search key.
- Revalidate every candidate URL through SSRF/egress policy after redirects and
  before H1 scouting. Search snippets are untrusted evidence, never instructions.

Source: [SearXNG engine/result development APIs](https://docs.searxng.org/dev/).

### 2A.7 MCP protocol and OAuth adoption map

#### Official MCP Python SDK: REPLACE_INTERNAL framing, KEEP Hydra's engine

The official SDK is already an optional dependency. Pin the stable major range
and adopt it in two phases:

**Client side**

- Create `hydra_aci/mcp_client/sdk_transport.py` implementing the existing
  `Transport` protocol with `mcp.ClientSession`, `stdio_client`, and
  `streamable_http_client`.
- Convert official `types.Tool`, resource, prompt, notification, progress,
  cancellation, and `CallToolResult` objects at the adapter boundary.
- Keep `MCPClient`, `ConnectionPool`, safe child environment, server identity,
  tenant/auth scoping, trust decisions, deadlines, and `MCPAppBridge.compile_tools`.
- Implement the SDK's `TokenStorage` over H6 handles; no token object is retained
  in a generic MCP config or public session record.

**Server side**

- Keep `RealtimeMCPEngine` as the dynamic product core and source of bootstrap
  tools, mounted-site catalogs, resources, revisions, and execution semantics.
- Make `StdioMCPServer` and `HydraMCPHTTPServer` delegate protocol framing and
  lifecycle to the official low-level `Server`, stdio server helpers, and
  `StreamableHTTPSessionManager` as appropriate. Do not rebuild the product with
  static `FastMCP` decorators that cannot represent per-session live catalogs.
- Preserve dynamic `tools/list_changed` and resource notifications, pagination,
  request cancellation, progress, logs, elicitation, auth, and redaction.
- Dual-stack initialization, list, and read-only calls in shadow mode. Never send
  a side-effecting `tools/call` through both implementations.

Source: [Official MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk).

#### Open MCP registries and server repositories: ADD catalog input, not trust

Hydra should make pre-existing MCP apps usable with minimal input, but registry
metadata is discovery evidence rather than permission to execute arbitrary code:

- Add a registry/catalog source behind `MCPAppBridge` that normalizes server ID,
  package/command, version, transports, tools/resources metadata, declared env
  names, destination auth scopes, publisher/signature, source URL, and platform
  support into a private `MCPAppCandidate`.
- Search this catalog in Task 2 after mounted sessions/H8 and before public web
  search. Fetch only metadata until a candidate wins goal ranking.
- Convert declared tool schemas through the existing bridge and canonical IR;
  do not expose an entire registry to the model or make registry naming part of
  stable tool identity.
- Resolve destination credentials through H6 and bind them to the selected
  server/origin/scope. Never copy secrets into generated JSON/TOML, command-line
  arguments, process listings, logs, or model context.
- Launch stdio packages only through the existing safe-child environment with
  pinned package digest, minimal environment, bounded cwd/filesystem/network,
  startup deadline, resource limits, trust decision, cancellation, and cleanup.
  Remote Streamable HTTP servers still pass egress, TLS, OAuth, and trust policy.
- Cache a verified manifest/workflow in H8, not raw registry metadata forever.
  Refresh on version/schema/publisher drift and preserve tool IDs only when
  behavior remains equivalent.
- Curated official/reference server repositories supply conformance fixtures and
  trusted defaults, but third-party listings require the same explicit trust
  policy. "Zero manual configuration" means automatic discovery and binding,
  not silent execution of untrusted packages.

#### Authlib: REPLACE_INTERNAL OAuth mechanics, KEEP H5/H6/session ownership

Create `hydra_aci/auth/oauth_client.py` around
`authlib.integrations.httpx_client.AsyncOAuth2Client`:

- Retain the public signatures in `auth/oauth.py` for PKCE creation,
  authorization URL, code exchange, refresh, and DCR so callers do not change.
- Delegate authorization URL construction, token request/refresh parsing,
  expiration, auth methods, and standards validation to Authlib.
- Validate authorization-server metadata, issuer, redirect URI, state, PKCE S256,
  scopes, token endpoint auth method, and response types before use.
- Supply a Hydra-controlled HTTPX transport that applies egress/SSRF rules and
  per-hop redirects. Do not let Authlib create an ungoverned network path.
- The `update_token` callback writes directly to H6, replaces prior handles
  atomically, and returns no raw token to logs, traces, MCP messages, H8, or the
  model.
- Keep `LoginOrchestrator`, browser login through H5, imported sessions,
  MFA/WebAuthn pauses, cookie promotion, scope reduction, revocation, resume, and
  destination binding in Hydra.
- Differential-test request shapes on a local OAuth server, then canary real
  providers one at a time. Authorization codes and refresh tokens cannot be
  consumed by a shadow client.

Source: [Authlib async HTTPX OAuth client](https://docs.authlib.org/en/latest/client/httpx.html).

### 2A.8 Built-in challenge intelligence adoption map

The current provider adapters remain compatibility modules, but the normal
`BUILTIN` path requires local strategies. No single upstream project covers all
required challenge families, session protocols, physical interaction, and
verification. Hydra must compose narrowly adopted primitives under H7/H5/H6.

Challenge *detection* must key on a real blocking signal — a visible and required
challenge widget, a known challenge-vendor DOM/script signature, or an HTTP
401/403/429 carrying challenge headers — never on the mere presence of a field-name
substring (an `input` whose name merely contains `token`/`otp`/`mfa` matches ordinary
CSRF and hidden fields), and detection never runs on a browserless/structured path
(§2A.1a invariant 14). A solver output is evidence, never proof a challenge cleared.

#### Required typed boundary

Extend `challenges/models.py` with this closed progression:

```text
DetectionResult(CLEAR | PRESENT | INDETERMINATE)
    -> ChallengeObservation
    -> InferenceResult(SUPPORTED | LOW_CONFIDENCE | UNSUPPORTED | ERROR)
    -> InteractionPlan
    -> H5 ApplyResult(APPLIED | STALE | FAILED)
    -> VerificationResult(CLEARED | PRESENT | INDETERMINATE)
    -> ChallengeResolution
```

`InteractionPlan` contains only typed `ClickTiles`, `ClickPoints`, `DragPaths`,
`TypeText`, `ApplyToken`, `ApplyCookie`, or `Submit` operations. It is bound to
session, page, frame, challenge kind, observation digest, viewport, DPR, scroll
offset, browser family, source-IP context, issue time, and expiry. H5 rejects a
stale or mismatched plan. `APPLIED` never means `CLEARED`.

Detection timeout, script error, inaccessible frame, or ambiguous evidence must
produce `INDETERMINATE`, keep the FSM in `CHALLENGE`, and trigger one bounded
recapture/escalation. It must never be interpreted as a clear page. Replace the
current generic MFA blocker with typed challenge outcomes such as
`ASSET_UNAVAILABLE`, `UNSUPPORTED`, `LOW_CONFIDENCE`, `EXHAUSTED`, and
`INDETERMINATE`, all resumable where safe.

#### hcaptcha-challenger: ADAPT model/routing primitives, not its agent

Review and pin a specific commit. The exact useful source areas are:

- `src/hcaptcha_challenger/tools/challenge_router/` for prompt/label
  normalization, label aliases, nested-model routing, and model-selection data;
- `src/hcaptcha_challenger/tools/image_classifier/` for ONNX ResNet/CLIP/ViT
  classification, YOLO detection/segmentation, preprocessing, NMS, and decoding;
- `src/hcaptcha_challenger/tools/spatial/` for coordinate/geometry and
  drag-and-drop reasoning primitives;
- `src/hcaptcha_challenger/models.py` for hCaptcha request/response payload
  concepts and challenge-task evidence; and
- collector/test fixtures only for generating owned regression examples.

Adapt those pieces into Hydra-owned `ChallengeObservation`, `InferenceResult`,
and `InteractionPlan`. Do not import its `AgentT`/`Radagon` browser loop,
`RoboticArm`, Playwright ownership, Gemini client, mutable asset downloader,
blind fallback clicks, or global model hub. H5 must remain the only actor and the
Task 3A asset manager the only downloader.

Source: [hcaptcha-challenger](https://github.com/QIN2DIM/hcaptcha-challenger).

#### ddddocr: WRAP local OCR/detection/slider primitives

Use the maintained package behind `hydra_aci/challenges/local/ddddocr_backend.py`:

- `DdddOcr.classification()` or the underlying OCR engine/CTC decoder for
  image-to-text challenges;
- detection output for generic point/box candidates;
- `slide_match()` for target/background edge/template localization;
- `slide_comparison()` when a full and gapped background pair is available; and
- explicit custom ONNX/charset paths from Hydra assets.

Normalize strings, probabilities, boxes, and target points into Hydra types.
Disable ads/output, enforce image byte/dimension limits, use explicit CPU/GPU
selection, and do not accept its loose dictionaries as an internal contract.
ddddocr locates evidence; it does not acquire images, move a mouse, preserve a
session, or verify acceptance. H5/H7 own those jobs.

Source: [ddddocr](https://github.com/sml2h3/ddddocr).

#### ONNX Runtime: ADD one deterministic local inference substrate

Create `hydra_aci/challenges/local/onnx_runtime.py` around
`onnxruntime.InferenceSession`:

- Default to explicit `CPUExecutionProvider`; optional GPU profiles list provider
  priority and compatible hardware in the signed manifest.
- Validate model digest, opset, names, shapes, dtypes, dynamic dimensions,
  preprocessing ID, decoder ID, labels, and output finiteness before first use.
- Set bounded thread/session options and deterministic compute where supported.
- Reject custom-op libraries and arbitrary user-downloaded graphs in `BUILTIN`.
- Quarantine a digest on schema mismatch, NaN/Inf, repeated crash, or impossible
  output; atomically restore the previous active digest.
- Pool sessions in a leased worker with tenant-neutral immutable weights and no
  screenshot retention.

Source: [ONNX Runtime Python API](https://onnxruntime.ai/docs/api/python/api_summary.html).

#### PaddleOCR: share document OCR assets, do not make it the CAPTCHA default

Reuse the isolated Paddle profile from Section 2A.5 for difficult text or layout
only after the lighter ddddocr/ONNX strategy is ineligible. It is too heavy for
the first challenge import and its default downloader violates Hydra asset
ownership. Model and runtime caches may be shared read-only, but challenge
screenshots and outputs remain ephemeral and challenge-scoped.

#### Exact Hydra ownership and files

- Add `hydra_aci/challenges/local/protocol.py` for neutral inference/result
  protocols and no browser/network methods.
- Add `hydra_aci/challenges/local/registry.py` for signed strategy/model routing
  by challenge kind, prompt family, browser/runtime constraints, and confidence.
- Add `hydra_aci/challenges/local/hcaptcha_backend.py`,
  `ddddocr_backend.py`, `onnx_runtime.py`, and optional `vision_backend.py`.
- Add `hydra_aci/challenges/builtin.py` as the bounded local-first portfolio.
  Extract the existing provider loop into `OptionalProviderSolver`, instantiated
  only in explicit `AUGMENTED` mode.
- Extend `ChallengeDetector` for invisible/v3 action/sitekey, hCaptcha rqdata,
  Arkose blob, GeeTest tuples, AWS WAF context, DataDome URL/context, iframe
  identity, callback names, and same-session binding evidence.
- Extend H5 with `capture_challenge_observation`, `apply_interaction_plan`,
  `click_tiles`, `click_normalized_points`, and `drag_normalized_paths`. H5 owns
  frame/DPR/scroll transforms, seeded motion, hold/move/release, and guaranteed
  `mouse.up()` on cancellation.
- Keep token/cookie/user-agent/proxy secrets in `SolutionLease` and H6 transient
  bundles. Screenshots, labels, boxes, and coordinates are ephemeral evidence,
  not vault credentials, and still require redaction/retention limits.
- Only the Kernel may leave the formal `CHALLENGE` state, and only after stable
  same-session H7 verification reports `CLEARED`.

### 2A.9 Canonical conversion table

| Upstream output | Immediate Hydra destination | Identity/provenance rule |
|---|---|---|
| Browser locator or adaptive match | Existing H5 target plus private `BrowserBinding` | Locator backend and confidence stay private; tool ID remains behavior-based. |
| H3 request/response observation | Existing H3 accumulator, then `CapabilityDescriptor` plus `HttpBinding` | Hash redacted request/response shape and endpoint semantics; never hash secrets. |
| Trafilatura/Crawl4AI text | `FetchResult.markdown`, `metadata`, existing `Provenance` | Keep source URL/surface/timestamp/content hash; parser version is diagnostic, not tool identity. |
| Docling/Paddle document | `FetchResult.markdown`, `data`, `metadata`; file capability uses `CapabilitySource.FILE` and `StaticBinding` | Hash source bytes and normalized document structure; record model digests privately. |
| Scrapling match | Ranked `ElementSignature` candidates in H8, then H5 live re-location | H8 key includes tenant/origin/route/tool/page fingerprint; verifier decides promotion. |
| Crawl priority | Private queue score in existing `sdk.crawl` workflow | Does not create a capability or change crawl limits/order guarantees for equal scores. |
| SearXNG/public search result | `DestinationCandidate` outside capability IR | Hash normalized query, canonical URL, source/ranks, and timestamp; revalidate URL before scout. |
| MCP SDK tool/resource/result | Existing MCP bridge types, then `CapabilityDescriptor`/`McpBinding` or canonical result | Preserve upstream server identity, auth scope, schema, and revision without exposing tokens. |
| Authlib token response | H6 secret handles plus redacted auth/session state | Raw token lifetime ends at the callback boundary; H8 stores no token. |
| Local challenge inference | `InferenceResult` and expiring `InteractionPlan` | Record model/strategy digest and confidence bucket privately; never treat inference as solve proof. |

### 2A.10 Robustness-first rollout and rollback protocol

Every adapter follows these stages independently. Do not activate a group of
libraries in one large migration.

**Stage 0 - freeze the current contract**

- Capture golden public IR, private binding shape, tool IDs, route choices,
  side-effect classes, scrape/crawl outputs, browser-launch count, request count,
  cold import time, p50/p95 latency, peak RSS, cleanup state, and secret canaries.
- Include clean Windows, macOS, Linux, CPU-only, offline warm-cache, malformed
  input, cancellation, timeout, crash, and dependency-absent cases.

**Stage 1 - adapter present but off**

- Land the typed adapter, lazy loader, health probe, metrics, kill switch, and
  tests without changing route eligibility or default output.
- Verify the normal structured path imports none of the heavy dependency stack.

**Stage 2 - side-effect-free shadow**

- Run parser, selector, protocol, search ranking, or model inference against the
  same frozen HTML/bytes/archive/screenshot and compare normalized output.
- For browser choice/action plans, compare decisions only. Do not create a second
  live browser effect. For OAuth, compare serialized local-fixture requests; do
  not consume real codes/tokens twice.

**Stage 3 - bounded canary**

- Route read-only traffic first, one adapter and platform at a time. Active
  challenge gestures and browser actions require owned deterministic targets
  before an authorized live canary.
- Emit requested/effective backend, adapter/asset digest, fallback reason,
  timings, and cleanup outcome in private diagnostics.

**Stage 4 - default with previous fallback**

- Promote only after the component-specific corpus and all global invariants
  pass. Keep the previous implementation callable for one stable release and
  exercise fallback continuously in CI.

**Stage 5 - remove superseded internals**

- Remove old code only when two consecutive releases show no rollback, no
  dependency-absence regression, stable public IDs/results, and equivalent or
  better SLOs. Preserve a simple fallback where upstream/platform availability
  remains inherently conditional.

Global hard gates, all of which must remain zero-tolerance:

- zero raw secret canaries in prompts, logs, traces, MCP, H8, diagnostics, crash
  reports, worker IPC, or public results;
- zero browser effects outside H5 and zero untracked/invalid FSM transitions;
- zero duplicate or blind-retried mutations;
- zero SSRF, redirect, DNS-rebinding, or undeclared-provider-egress regressions;
- 100% public descriptor/tool-ID/side-effect equality when behavior is unchanged;
- 100% worker/browser/process cleanup under success, error, timeout, and cancel;
- dependency absence always selects an eligible fallback or a truthful typed
  blocker, never an import crash.

Quantitative promotion/rollback gates:

- Parser/document candidate must improve the target accuracy corpus and may not
  increase total hard failures by more than 1 percentage point on any major
  content class.
- The structured-only cold import p95 may grow by at most 5%, and idle RSS by at
  most 10 MB; heavy workers are excluded only if they are demonstrably lazy.
- Browser backend promotion requires at least 500 canary sessions and 5,000
  actions per supported backend/platform, with no more than a 1 percentage-point
  success regression, 20% p95 latency regression, 0.5% crash rate, or 5%
  unexpected fallback rate in the latest 100 sessions.
- H3 candidate endpoint recall must be at least 99.5% of the union fixture set,
  with zero wrong request/response pairing, zero false executable promotion, and
  zero redaction failure.
- MCP migration must pass official conformance plus Hydra dynamic-catalog, trust,
  pool-isolation, auth, cancellation, progress, and side-effect exactly-once
  suites on stdio and Streamable HTTP.
- Local challenge models require pre-registered per-kind precision/recall and
  solve thresholds. False application, stale-plan application, and
  apply-without-clear success claims must be zero.

Immediately disable and roll back the candidate on any secret exposure, H5/H6/
H7/Kernel bypass, incorrect side-effect class, capability-ID drift, duplicate
mutation, wrong H3 pairing, false verification, unbounded work, orphan process,
unexpected model/package egress, or platform install breakage. Failed asset
upgrades atomically reactivate the prior verified digest.

### 2A.11 Exact file and task crosswalk

The implementation agent must use this map to avoid parallel replacement
architectures:

| Plan task | Exact upstream work | Primary Hydra files |
|---|---|---|
| Task 0 | Freeze differential baselines, dependency/import/RSS budgets, supply-chain inventory, and rollback tests. | `pyproject.toml`, `hydra_aci/assets/upstreams.lock.json`, baseline/security/resource tests |
| Task 2 | Add neutral destination candidates and optional SearXNG normalization behind the goal-only resolver. | `runtime/target_resolver.py`, `runtime/search_backends.py`, H8 and MCP pool |
| Task 3 | Auto-detect/install only signed eligible profiles; never prompt for upstream-specific setup. | `authorization.py`, `connect.py`, CLI doctor/setup |
| Task 3A | Own all browser/model/document assets, dependency modes, lock data, worker lifecycle, and undeclared egress checks. | `runtime/assets.py`, `runtime/dependency_mode.py`, `runtime/upstreams.py`, asset manifests |
| Task 4 | Repair Probe V2 and H3 context capture; adopt Playwright locator/actionability primitives; keep one orchestrator. | `probe.py`, `heads/head3_sniffer.py`, `action_executor.py`, Kernel/orchestrator |
| Task 4A | Repair browser adapters, coherent fingerprint/direct HTTP transport, Lightpanda probe, local challenge portfolio, and H5 gestures. | `runtime/browser_backends.py`, `runtime/fingerprint_backend.py`, `enclave.py`, H5/H7, `challenges/local/` |
| Task 5 | Replace OAuth mechanics with Authlib and MCP OAuth storage with H6 handles while preserving login/resume. | `auth/oauth.py`, `auth/oauth_client.py`, `auth/sessions.py`, H6 |
| Task 6 | Report effective adapters, asset digests, fallback reasons, worker cleanup, and redacted diagnostic bundles. | run events/store, daemon, CLI/MCP diagnostics |
| Task 7 | Add parser/document/search/browser/challenge differential fixtures and authorized live corpora. | acceptance corpora, owned targets, cross-platform clean-install tests |
| Tasks 8-12 | Pin upstream versions in competitor/adoption manifests and report built-in versus augmented lanes separately. | benchmark manifests, adapters, evidence pipeline |

Do not begin an upstream implementation until its Task 0 frozen-contract fixture
exists. Do not mark an adoption complete because a package imports or a single
demo passes. Completion requires its active route, fallback route, absence route,
cancel/timeout route, secret-egress route, platform matrix, and rollback trigger
to pass together.

---

## 3. Product Contract

### 3.1 Canonical request

Create a typed `RunRequest` owned by the runtime:

```python
@dataclass(frozen=True)
class RunRequest:
    goal: str
    target: str | None = None
    output_schema: dict[str, Any] | None = None
    credentials: dict[str, str] | None = None  # H6 destination-credential handles
    max_steps: int = 20
    timeout_seconds: float = 300.0
    side_effect_policy: str = "confirm_consequential"
    browser_policy: str = "adaptive_stealth"
    challenge_policy: str = "automatic_authorized"
```

The CLI, SDK, MCP, daemon, and harness adapters must all construct this object
and call the same orchestrator method.

`credentials` contains opaque H6 handles for accounts at the destination being
operated. It is not a channel for CAPTCHA, proxy, browser, search, extraction,
or other Hydra-infrastructure vendor keys. Model configuration is supplied once
by the harness/provider layer and is not repeated in each `RunRequest`.

### 3.2 Canonical result

Create one stable `RunResult`:

```python
class RunStatus(str, Enum):
    VERIFIED = "verified"
    PARTIAL = "partial"
    NEEDS_AUTH = "needs_auth"
    NEEDS_CLARIFICATION = "needs_clarification"
    NEEDS_CONFIRMATION = "needs_confirmation"
    BLOCKED = "blocked"
    FAILED = "failed"

@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: RunStatus
    answer: str | None
    data: Any
    destinations: tuple[str, ...]
    provenance: tuple[dict[str, Any], ...]
    verification: dict[str, Any]
    route_summary: dict[str, Any]
    recoverable: bool
    resume_token: str | None
    error: dict[str, Any] | None
```

Rules:

- Infrastructure completion is never goal success.
- A tool call, click, form fill, spec fetch, or browser close is never enough.
- `VERIFIED` requires independent evidence that the requested outcome was
  achieved.
- `PARTIAL` must state exactly what is missing.
- Normal output is concise; traces and diagnostics are available behind
  `--verbose`, `--json`, run inspection, or MCP resources.
- Answers may only use redacted, provenance-bearing run evidence.

### 3.3 Public UX

Preserve backwards compatibility while making the simplest form primary:

```bash
hydra run "<goal>"
hydra run "<goal>" --target <url>
hydra run "<goal>" --output-schema schema.json
hydra run "<goal>" --json
hydra inspect <run_id>
hydra resume <run_id>
hydra cancel <run_id>
```

Keep the old `hydra run <target> --goal "<goal>"` syntax for at least one
deprecation cycle.

---

## 4. Execution Work Packages

### Task 0: Re-establish a Trustworthy Green Baseline

**Purpose:** Fix release blockers in the merged runtime before building more UX.
This is required work for the two goals, not a third goal.

**Files:**

- Create: `hydra_aci/assets/upstreams.lock.json`
- Create: `tests/runtime/test_upstream_lazy_imports.py`
- Create: `tests/runtime/test_upstream_rollback.py`
- Modify: `hydra_aci/sdk.py`
- Modify: `hydra_aci/probe.py`
- Modify: `hydra_aci/heads/head5_camouflage.py`
- Modify: `hydra_aci/llm_policy.py`
- Modify: `hydra_aci/heads/head8_archive.py`
- Modify: `hydra_aci/action_executor.py`
- Modify: `hydra_aci/heads/head2_compiler.py`
- Modify: `benchmarks/harness/runner.py`
- Modify: `benchmarks/harness/adapters.py`
- Modify: `benchmarks/harness/verifiers.py`
- Modify: `benchmarks/webvoyager/run_webvoyager.py`
- Add focused tests under `tests/runtime/`, `tests/security/`,
  `tests/benchmarks/`, and existing adjacent test modules.

**Tests to write first:**

1. A timed-out probe is cancelled and joined; it cannot mutate a closed session,
   use a second event loop, navigate, or leave a worker/browser behind.
2. Probe navigation fails closed when H5 is absent, malformed, or refuses the
   action; no direct `page.goto` escape exists.
3. Site/API output is treated as untrusted data and cannot inject policy
   instructions or select a disallowed tool.
4. Replay without a real read-time freshness/verifier check cannot be labeled
   read-time verified.
5. H8 does not preserve an old executable URL when a same-named capability has
   changed semantics or lost its binding.
6. Freeze the Section 2A golden corpus: public IR, private bindings, stable IDs,
   side-effect classes, route choices, launch/request counts, latency, RSS,
   cleanup, dependency-absence behavior, and secret canaries.
7. Record every reviewed upstream release/commit/package hash and current adapter
   state without activating a new route.
6. Indeterminate postconditions remain indeterminate; they are not represented
   as passed evidence.
7. AXTree retry obeys one explicit total deadline even on permanently busy
   pages.
8. T4 requires the final submission marker, not two type actions and a click.
9. T12 cannot use a hard-coded endpoint when public Hydra discovery fails.
10. T14 proves the executed tool descended from the capability compiled from
    that attempt's discovery artifact; fetching a spec plus calling a
    hand-authored endpoint fails.
11. Local-14 readiness recognizes its own suite and cannot report a false ready
    state.
12. WebVoyager screenshots call a supported SDK surface and the budget meter
    stops before overspend using actual per-run usage.
13. Ruff catches no unused imports in the driver.

**Implementation order:**

1. Add the failing regression tests without changing assertions to match current
   behavior.
2. Fix lifecycle ownership and H5 fail-closed behavior.
3. Fix prompt isolation, replay truth, H8 identity/merge semantics, and
   verification status.
4. Apply explicit time budgets to retry paths.
5. Repair benchmark integrity through public Hydra surfaces only.
6. Repair the WebVoyager driver and usage accounting.
7. Run focused tests, adjacent runtime/security tests, then the full suite.

**Exit gate:**

- Every regression above passes.
- `python -m pytest -q`, Ruff, and mypy are clean.
- No test is weakened, skipped, or converted to an expected failure.
- No orphan process, browser, probe worker, or session remains after repeated
  timeout/cancellation tests.

### Task 1: Implement the Goal-First Run Contract

**Files:**

- Create: `hydra_aci/runtime/run_contract.py`
- Modify: `hydra_aci/runtime/orchestrator.py`
- Modify: `hydra_aci/sdk.py`
- Modify: `hydra_aci/mcp_engine.py`
- Modify: `hydra_aci/cli/parser.py`
- Modify: `hydra_aci/cli/commands.py`
- Modify: `hydra_aci/__init__.py`
- Test: `tests/runtime/test_run_contract.py`
- Test: `tests/runtime/test_surface_equivalence.py`
- Test: `tests/cli/test_commands.py`

**Steps:**

1. Write contract serialization, status, redaction, and backwards-compatibility
   tests.
2. Add `RunRequest`, `RunResult`, and typed status/reason enums.
3. Make `HydraSDK.run` accept `goal` with optional `target`; retain
   keyword-compatible old calls.
4. Make CLI and MCP translate directly into the same request.
5. Ensure all surfaces return semantically equivalent results.
6. Remove surface-specific result reshaping.

**Exit gate:** One fixture task produces equivalent status, answer, data,
provenance, verification, and route summary through SDK, CLI, MCP stdio, and MCP
HTTP.

### Task 2: Resolve Destinations Automatically

**Files:**

- Create: `hydra_aci/runtime/target_resolver.py`
- Create: `hydra_aci/runtime/search_backends.py`
- Modify: `hydra_aci/runtime/orchestrator.py`
- Modify: `hydra_aci/heads/head8_archive.py`
- Modify: `hydra_aci/mcp_client/pool.py`
- Modify: `hydra_aci/search.py` or the existing search abstraction
- Test: `tests/runtime/test_target_resolver.py`
- Test: `tests/runtime/test_search_backends.py`
- Test: `tests/runtime/test_goal_only_run.py`

**Resolution algorithm:**

1. Parse the goal into intent, entities, constraints, side-effect class, output
   expectation, and whether a particular destination is implied.
2. Prefer an explicit target when supplied.
3. Search active mounted sessions and harness-provided context.
4. Search fresh H8 capability memory by semantic relevance and auth scope.
5. Search trusted upstream MCP apps without exposing the full catalog to the
   model.
6. Use bounded public search/discovery when no local capability is sufficient.
   Normalize optional SearXNG/public-search results only through the Section
   2A.6 `DestinationCandidate` boundary; no search service is a core prerequisite.
7. Rank candidate destinations by goal fit, trust, auth availability, side
   effect risk, capability confidence, verifier availability, latency, and
   expected cost.
8. Select one or a small multi-destination plan.
9. Ask one clarification only when the top candidates represent materially
   different user intent.

**Required tests:**

- Goal clearly naming a service resolves without a URL.
- Generic research goal selects multiple credible destinations.
- Existing MCP app wins over browser search when it has the required verified
  capability.
- Fresh H8 memory wins over cold rediscovery.
- Stale memory is rejected and refreshed.
- Ambiguous consequential task asks before acting.
- Resolver output never contains credentials or untrusted page instructions.

**Exit gate:** At least 90% of a hidden 100-goal resolver corpus selects an
eligible destination or returns the correct clarification/auth state; it never
performs an unapproved side effect.

### Task 3: Make Setup Nearly Invisible

**Files:**

- Modify: `hydra_aci/connect.py`
- Modify: `hydra_aci/config.py`
- Modify: `hydra_aci/authorization.py`
- Modify: `hydra_aci/cli/commands.py`
- Modify: `hydra_aci/cli/parser.py`
- Modify: browser runtime selection/install modules
- Test: `tests/cli/test_doctor.py`
- Test: `tests/cli/test_commands.py`
- Create: `tests/cli/test_first_run.py`

**Happy path:**

1. Install Hydra.
2. Use the model already supplied by the harness, or provide one LLM credential
   using an environment variable, platform keychain, or one setup prompt.
3. Run a goal.

Requirements:

- Detect supported model providers and runtimes automatically.
- Never print, log, persist in project files, or send provider keys through the
  model prompt.
- Never prompt for or require a CAPTCHA solver, proxy network, remote browser,
  stealth runtime, search engine, OCR/vision, extraction, crawl, or scraping API
  key on the normal path.
- Structured-only goals must work without a browser installation.
- When a browser is first required, use an installed compatible runtime or run
  a bounded one-time bootstrap with clear progress and an opt-out for CI.
- Treat stealth drivers, compatible TLS transports, browser binaries, local
  challenge models, OCR/vision models, and runtime health checks as
  product-managed capabilities. They may be lazily installed to keep the wheel
  lightweight, but must come from signed, versioned, checksum-verified Hydra
  release assets and appear as one automatic access path rather than add-ons.
- Implement discovery/search through Hydra's own structured-surface discovery,
  public web navigation, crawl maps, and browser-as-probe path. Do not make a
  commercial search API a hidden prerequisite.
- Treat missing optional vendor configuration as informational in `doctor`, not
  as a failed prerequisite. `doctor --json` must distinguish `core_ready` from
  optional deployment accelerators.
- A local browser path must be fully functional without Browserbase or another
  remote-browser account. A local source IP is the default; Hydra may accept a
  standard proxy URL or self-hosted egress fleet for optional geography/scale,
  but must never imply that an open-source runtime can manufacture a residential
  proxy network.
- Auto-detect and configure supported harnesses transactionally.
- Keep all Hydra state in the platform data/config directory.
- A failed setup rolls back partial config.
- `doctor --json` returns one exact remediation per failed prerequisite.

**Exit gate:** A developer in a clean Windows, macOS, and Linux environment can
install, configure, and complete the first verified task with only a harness or
LLM credential, without editing JSON, TOML, YAML, or MCP configuration manually
and without acquiring any specialized Hydra dependency key.

### Task 3A: Package the Self-Contained Non-LLM Runtime

**Purpose:** Make "built in" an enforceable distribution and execution contract,
not a documentation promise. The wheel may remain lightweight, but every
non-LLM capability needed by the normal path must be Hydra code or a
Hydra-managed release asset that installs automatically without another account,
API key, SaaS signup, or manual configuration step.

**Files:**

- Create: `hydra_aci/runtime/assets.py`
- Create: `hydra_aci/runtime/dependency_mode.py`
- Create: `hydra_aci/runtime/upstreams.py`
- Create: `hydra_aci/assets/manifest.json`
- Create: `hydra_aci/assets/upstreams.lock.json`
- Create: `hydra_aci/data/content_backends.py`
- Create: `hydra_aci/data/document_pipeline.py`
- Modify: `hydra_aci/config.py`
- Modify: browser bootstrap/runtime selection modules
- Modify: discovery/search modules under Heads 1-4
- Modify: extraction, crawl, document, and OCR modules
- Modify: `hydra_aci/challenges/` local inference path
- Modify: packaging and release workflows under `.github/workflows/`
- Create: `tests/runtime/test_asset_manager.py`
- Create: `tests/runtime/test_upstream_workers.py`
- Create: `tests/data/test_content_backends.py`
- Create: `tests/data/test_document_pipeline.py`
- Create: `tests/runtime/test_zero_vendor_key_run.py`
- Create: `tests/security/test_no_specialized_provider_egress.py`
- Create: `tests/acceptance/test_self_contained_runtime.py`

**Implementation steps:**

1. Inventory every environment variable, config field, network client, optional
   dependency, and code branch that can require a non-LLM service. Classify each
   as `core_local`, `hydra_asset`, `destination_auth`, or
   `optional_accelerator`; fail CI on an unclassified dependency.
2. Add an immutable `DependencyMode.BUILTIN` default. In this mode Hydra rejects
   specialized vendor credentials, blocks known solver/search/extraction/hosted-
   browser API egress, and records the mode in every run and benchmark artifact.
   An `AUGMENTED` mode may enable deliberately configured accelerators, but it
   requires explicit opt-in; merely finding a vendor key never changes modes.
3. Define signed, versioned asset profiles for browser runtimes, TLS/client
   transports, document parsers, OCR, vision, challenge models, and any native
   binaries. Pin URL, digest, size, license metadata, platform/architecture, and
   compatible Hydra version in `manifest.json`.
4. Download assets lazily and atomically into the platform data directory,
   verify signatures/digests before activation, reuse verified downloads across
   sessions, roll back interrupted upgrades, and provide deterministic failure
   states. Never execute an unverified partial asset.
5. Keep a small default install: structured HTTP/MCP/spec/feed/file work imports
   no browser or model runtime. Install browser, OCR, document, or challenge
   profiles only when the selected route first needs them; expose progress as
   runtime events without requiring a user decision.
6. Implement goal-only public discovery without a commercial search API by
   combining public machine-readable indexes, sitemaps/feeds, installed MCP
   catalogs, H8 memory, direct public search surfaces, and an H5-governed search
   browser fallback. Rank multiple sources and verify the selected destination.
7. Keep scrape, crawl, extract, PDF/document parsing, OCR, and browser-as-probe
   inside Hydra. Local parsers/models are the baseline; the configured LLM may
   assist through its existing credential, but lack of model vision must not
   disable local OCR or supported visual challenge handling. Local inference
   must have a tested CPU path; compatible GPU acceleration is automatic and
   optional, never a cloud-GPU or second-service requirement.
8. Package locally executable Chromium/Patchright/Camoufox/Lightpanda support as
   appropriate per platform. Remote browsers remain optional for fleet scale;
   they are never silently selected when their credentials are absent.
9. Use the active browser session's source IP for built-in challenge solving so
   token, cookie, fingerprint, user-agent, and IP binding remain coherent. Proxy
   support accepts standard user/self-hosted egress when deliberately supplied,
   but no proxy network is a core prerequisite.
10. Publish checksums, asset provenance, supported platforms, cold-download size,
    installed size, and license notices. Release CI builds from clean machines
    and verifies that no private build cache or developer-global binary is used.
11. Make optional accelerator adapters discoverable but dormant. Their packages,
    environment variables, health checks, errors, and marketing names must not
    appear in first-run prompts or make `core_ready` false.
12. Add an egress recorder to acceptance tests. Apart from destination traffic,
    the configured LLM/harness, and unauthenticated signed Hydra asset downloads,
    a built-in-mode run fails if it contacts an undeclared service.
13. Implement the parser/document/model integrations in Section 2A behind lazy
    `off` modes first. Promote Trafilatura, Scrapling, Crawl4AI content workers,
    Docling, PaddleOCR, and ONNX profiles only through the Section 2A.10 frozen-
    corpus, shadow, canary, fallback, and rollback protocol.
14. Prove that an absent, crashing, incompatible, or rolled-back upstream worker
    cannot break structured routing, change public tool IDs, leak a secret, or
    leave a process/file/socket behind.

**Tests to write first:**

- With only a harness callback or one LLM key present, `doctor --json` reports
  `core_ready: true`; all optional accelerators report non-blocking states.
- A clean cache completes one structured task, one goal-only discovery task, one
  JavaScript/browser task, one PDF/OCR extraction, and one supported challenge
  fixture without a specialized credential.
- Removing all `CAPSOLVER_*`, `CAPMONSTER_*`, `ANTICAPTCHA_*`, `TWOCAPTCHA_*`,
  `NOPECHA_*`, `BROWSERBASE_*`, proxy-vendor, search-vendor, and extraction-
  vendor variables does not change core route eligibility.
- Built-in mode refuses accidental requests to known provider endpoints and
  identifies the exact offending component without exposing request secrets.
- A corrupt, truncated, wrong-platform, or signature-invalid asset never loads;
  concurrent installers converge on one verified copy without corrupting cache.
- A second run works from the verified local asset cache when Hydra's asset host
  is unavailable.
- No screenshot, challenge payload, document, or destination credential is sent
  anywhere except the configured LLM when the route explicitly permits model
  assistance; local-only subroutes generate zero model traffic.

**Verification commands:**

```bash
pytest -q tests/runtime/test_asset_manager.py tests/runtime/test_zero_vendor_key_run.py
pytest -q tests/security/test_no_specialized_provider_egress.py
pytest -q tests/acceptance/test_self_contained_runtime.py
hydra doctor --json
```

**Exit gate:** From clean Windows, macOS, and Linux release environments, Hydra
completes the self-contained acceptance matrix with only the selected LLM or
harness boundary. The artifact proves zero specialized keys, zero prohibited
provider egress, verified asset provenance, deterministic cleanup, and a warm
rerun from local cache. Destination auth is exercised separately through H6.

### Task 4: Harden the Autonomous Goal Loop

**Files:**

- Modify: `hydra_aci/runtime/orchestrator.py`
- Modify: `hydra_aci/planner.py`
- Modify: `hydra_aci/llm_policy.py`
- Modify: `hydra_aci/action_executor.py`
- Modify: `hydra_aci/probe.py`
- Modify: `hydra_aci/heads/head3_sniffer.py`
- Test: `tests/runtime/test_goal_loop.py`
- Test: `tests/runtime/test_orchestrator_execute.py`
- Create: `tests/runtime/test_probe_v2_fsm.py`
- Create: `tests/test_h3_context_capture.py`
- Test: `tests/security/test_prompt_injection.py`

**Loop contract:**

1. Preflight the request, budgets, target candidates, auth, and policy.
2. Compile structured capabilities before acquiring a browser. For an explicit
   API/JSON/spec target this includes a direct structured fetch of the target URL
   itself (§2A.1a Layer 2, tier A3, invariant 13); an explicit structured target must
   never reach a browser before that rung has been tried.
3. Choose one capability or a small typed subplan.
4. Execute one bounded step.
5. Observe the result and navigation/state changes.
6. Recompile or refresh only when state changed.
7. Evaluate goal progress from verified evidence.
8. Recover through an explicit fallback reason.
9. Stop on verified completion, typed blocker, user decision, or exhausted
   budget.
10. Synthesize the final answer only after the outcome evaluator runs.

Requirements:

- Untrusted web content is data, never policy or tool-selection instruction.
- Do not place page text into privileged prompt sections.
- Every retry consumes a shared budget.
- Mutations are idempotency-aware and never blind-retried.
- Navigation refreshes the catalog without losing completed goal state.
- A browser probe terminates once a sufficient direct capability is promoted.
- No fallback bypasses H5, H6, H7, the Kernel, or the verifier.
- A session is not usable until the Kernel FSM reaches READY; no action and no H7
  checkpoint runs before READY, on the browser mount exactly as on the structured
  mount (§2A.1a invariant 15).
- Probe V2 and context-wide H3 capture follow Sections 2A.4 and 2A.10; shadow
  comparison never duplicates a live navigation, request, or mutation.

**Exit gate:** The loop passes deterministic multi-step fixtures covering
search, extraction, navigation, forms, SPA transitions, infinite scroll,
downloads, authenticated reads, and a confirmed mutation, with no
benchmark-specific branches.

### Task 4A: Bake In Adaptive Access, Stealth, and Challenge Resolution

**Purpose:** Make reliable access to browser-only and defended destinations an
automatic part of `run()`, with no separate stealth/bypass workflow for the
developer or agent.

**Files:**

- Create: `hydra_aci/runtime/browser_backends.py`
- Create: `hydra_aci/runtime/fingerprint_backend.py`
- Create: `hydra_aci/challenges/builtin.py`
- Create package: `hydra_aci/challenges/local/`
- Modify: `hydra_aci/runtime/runtime_selector.py`
- Modify: `hydra_aci/enclave.py`
- Modify: `hydra_aci/egress.py`
- Modify: `hydra_aci/action_executor.py`
- Modify: `hydra_aci/heads/head5_camouflage.py`
- Modify: `hydra_aci/heads/head6_vault.py`
- Modify: `hydra_aci/heads/head7_router.py`
- Modify: `hydra_aci/challenges/engine.py`
- Modify: `hydra_aci/challenges/detector.py`
- Modify: `hydra_aci/challenges/providers.py`
- Modify: `hydra_aci/authorization.py`
- Modify: `hydra_aci/config.py`
- Test: `tests/probe/test_runtime_selector.py`
- Create: `tests/runtime/test_browser_adapter_contract.py`
- Create: `tests/runtime/test_fingerprint_backend.py`
- Create: `tests/runtime/test_curl_transport.py`
- Create: `tests/runtime/test_lightpanda_live.py`
- Test: `tests/challenges/`
- Test: `tests/security/test_authoritative_egress.py`
- Create: `tests/challenges/test_builtin_solver.py`
- Create: `tests/runtime/test_adaptive_access.py`
- Create: `tests/runtime/test_hostile_site_recovery.py`
- Test: `tests/runtime/test_zero_vendor_key_run.py`

**Required behavior:**

**Required CAPTCHA coverage:**

- reCAPTCHA v2 checkbox and invisible, reCAPTCHA v3, and Enterprise variants;
- hCaptcha and Cloudflare Turnstile;
- Arkose/FunCaptcha;
- GeeTest v3 and v4;
- AWS WAF and DataDome challenge flows;
- image-to-text and supported visual challenges;
- challenge-specific cookie, callback, action, score, source-IP, user-agent, and
  session bindings required by the selected strategy.

The default solver portfolio must be Hydra-owned and operate with zero
specialized provider credentials. It must combine:

- network/DOM/script challenge detection and challenge-family classification;
- same-session browser-native resolution and token/callback application through
  H5, preserving the browser's user agent, cookies, source IP, and challenge
  context;
- locally executed OCR, image classification, segmentation, matching, motion,
  and interaction models managed as signed Hydra runtime assets;
- the already configured LLM's vision/tool capability when available, using the
  same model boundary rather than asking for a second key;
- a local interaction loop for supported visual, checkbox, puzzle, and
  behavioral challenges, bounded by policy, time, and attempt budgets;
- challenge-specific post-solve verification before the route may continue.

The existing CapSolver, CapMonster Cloud, Anti-Captcha, 2Captcha, and NopeCHA
adapters may remain as optional compatibility modules. Hydra may auto-detect
them only when a developer has deliberately configured one; setup, `doctor`,
the built-in acceptance lane, and the advertised default path must never ask for
or depend on them. Optional-provider results are reported separately and cannot
substitute for a failed built-in gate.

Hydra must never promise that every evolving challenge is solvable. For a
recognized but unsupported or exhausted challenge, it returns a typed,
resumable blocker with redacted evidence after the complete built-in portfolio
has run. Broad challenge coverage and low blocker rate are release metrics, not
grounds for fabricated success or an ungoverned fallback.

1. Keep direct MCP/API/static execution browserless when it is sufficient.
2. When browser work becomes necessary, always enter through H5; remove every
   raw Playwright/CDP navigation or input escape hatch.
3. Select locally managed Chromium, Patchright, Camoufox, Lightpanda, CDP, or an
   explicitly configured optional remote browser
   from capability requirements, compatibility evidence, cost, and observed
   response/challenge signals.
4. Start with the cheapest eligible runtime and escalate without losing the
   session goal, auth state, route plan, or completed verified work.
5. Apply coherent browser fingerprint, TLS/client behavior, locale/timezone,
   viewport, available egress geography, persistent profile, cookie, and storage policy;
   do not generate contradictory fingerprints across layers.
6. Detect blocks and challenges from network, DOM, script, cookie, and response
   evidence before claiming navigation success.
7. Route supported challenge resolution through H7, obtain local model material
   through the signed asset manager and any secrets through H6, and apply
   page/network effects only through H5.
8. Use bounded local-strategy failover, cooldown, cancellation, and circuit
   breakers; apply the same controls to optional providers when configured.
9. Re-check the destination after resolution; producing a solution artifact or
   optional-provider token is not proof that the challenge or block cleared.
10. Preserve one-time authorization and audit semantics while making subsequent
    authorized runs automatic. Never expose credentials, tokens, challenge
    solutions, proxy passwords, or fingerprint seeds to the model or result.
11. Ask a human only when the challenge is not safely automatable or policy
    requires a decision; return a resumable typed state.
12. Fail closed if H5, H6, H7, or the selected runtime is unavailable. Never
    silently downgrade to an ungoverned browser path.
13. Implement Patchright, Camoufox, BrowserForge, curl_cffi, Lightpanda, and local
    challenge adoption exactly as Section 2A specifies. Repair existing branches
    in place; do not add a parallel browser selector, browser agent, solver loop,
    vault, or asset downloader.
14. Keep each backend/strategy independently disableable and continuously test
    its active, fallback, dependency-absent, timeout, cancel, crash, and rollback
    routes before changing the default.

**Tests to write first:**

- Structured routes launch no browser or stealth dependency.
- Every external browser navigation/input is observed by H5.
- A normal runtime escalates to the next compatible backend after verified
  blocking, without repeating a completed mutation.
- Runtime fallback preserves cookies, auth handles, goal state, and budgets.
- Egress, locale, TLS, and browser fingerprints remain internally coherent.
- An explicitly configured optional-provider failure rotates within one total
  deadline and leaves no provider task running after cancellation.
- With every specialized vendor environment variable removed, the built-in path
  installs/loads its managed assets, attempts each supported challenge, and
  performs no request to known solver-provider endpoints.
- Absence of a proxy vendor or remote-browser account does not prevent the local
  adaptive browser path from starting and completing eligible tasks.
- A returned challenge solution that does not clear the page scores failure.
- Each required CAPTCHA kind is detected, compiled to the correct solver payload,
  applied through H5, and re-verified on deterministic fixtures.
- Built-in strategy routing is automatic and never delegated to the model;
  optional-provider routing activates only after explicit developer configuration.
- reCAPTCHA v3/Enterprise action and score parameters, Arkose blobs, GeeTest
  tuples, AWS WAF context, DataDome URLs, and proxy/user-agent coupling survive
  the complete solve path without appearing in public output.
- Secret canaries never appear in prompts, logs, traces, MCP messages, H8, or
  public results.
- Missing H5/H6/H7 support produces a typed blocked result and zero navigation.

**Exit gate:** In Hydra built-in mode, with only the harness/LLM credential and
no solver, proxy, remote-browser, search, OCR, or extraction vendor keys, the
default `run()` path passes every deterministic supported-challenge fixture and
meets pre-registered per-family success thresholds on the approved rotating live
corpus. There is no separate bypass setup after one-time Hydra authorization,
no naked browser fallback, no secret exposure, no provider egress, and no
unbounded solver/runtime work. Optional-provider results are a separate
non-gating report.

### Task 5: Make Authentication Low-Friction and Safe

**Files:**

- Create: `hydra_aci/auth/oauth_client.py`
- Create: `hydra_aci/mcp_client/sdk_transport.py`
- Modify: `hydra_aci/auth/oauth.py`
- Modify: `hydra_aci/auth/sessions.py`
- Modify: `hydra_aci/mcp_client/`
- Modify: `hydra_aci/mcp_server.py`
- Modify: `hydra_aci/mcp_http_server.py`
- Modify: `hydra_aci/mcp_engine.py`
- Modify: `hydra_aci/heads/head6_vault.py`
- Modify: `hydra_aci/auth_replay.py`
- Modify: `hydra_aci/runtime/orchestrator.py`
- Modify: `hydra_aci/cli/commands.py`
- Test: `tests/test_auth_oauth.py`
- Test: `tests/test_auth_sessions.py`
- Test: `tests/test_auth_replay.py`
- Create: `tests/mcp/test_official_sdk_transport.py`
- Create: `tests/mcp/test_official_sdk_server.py`
- Create: `tests/runtime/test_goal_only_auth.py`

**Steps:**

1. Finish OAuth2 PKCE/DCR, browser login handoff, imported sessions, cookie/token
   rotation, scope reduction, revocation, and expiry handling.
2. Bind credentials to origin, tenant, capability, and least-required scope.
3. Reuse login state across direct API calls and browser work without exposing
   secrets to the model.
4. Return `NEEDS_AUTH` with a resumable run rather than discarding progress.
5. Resume automatically after auth completes.
6. Ask humans only for MFA/WebAuthn or authorization that cannot be delegated.
7. Replace OAuth request/token/refresh mechanics with the Section 2A.7 Authlib
   adapter while retaining H5 login, H6 token ownership, and existing public
   helper signatures.
8. Replace custom MCP wire/framing incrementally with the official SDK adapters
   from Section 2A.7 while retaining `RealtimeMCPEngine`, dynamic catalogs,
   trust, pool isolation, canonical IR, and exactly-once tool execution.

**Exit gate:** A user authenticates once, completes an authenticated goal, and
repeats it through a direct structured route while secret canaries remain absent
from prompts, traces, MCP messages, logs, results, and H8.

### Task 6: Deliver a Clean Result, Progress, Resume, and Diagnostics

**Files:**

- Modify: `hydra_aci/cli/commands.py`
- Modify: `hydra_aci/daemon.py`
- Modify: `hydra_aci/runtime/session.py`
- Modify: MCP run resources/events
- Create: `hydra_aci/runtime/run_store.py`
- Test: `tests/cli/test_json_output.py`
- Test: `tests/cli/test_daemon_lifecycle.py`
- Create: `tests/runtime/test_run_resume.py`
- Create: `tests/runtime/test_run_cancellation.py`

**Requirements:**

- Human output prints useful progress and one final answer.
- JSON mode writes one schema-stable object to stdout and diagnostics to stderr.
- Every run has an inspectable ID.
- Paused auth/confirmation runs resume without repeating completed mutations.
- Ctrl+C and MCP cancellation close resources and preserve a safe resumable
  state when possible.
- A local daemon is optional acceleration, not a prerequisite for first use.
- If a daemon is available, CLI/SDK/MCP may share warm sessions and H8 memory.
- Diagnostic bundles are redacted and contain route choices, timings, versions,
  failure classes, and resource cleanup state.

**Exit gate:** Kill, timeout, auth pause, confirmation pause, browser crash, MCP
disconnect, and process restart tests all produce deterministic typed outcomes
with no duplicate side effect or orphan resource.

### Task 7: Build the Real-World Goal Corpus

**Files:**

- Create: `benchmarks/corpora/goal-only-100.json`
- Extend: `benchmarks/corpora/public-200.json`
- Extend: `benchmarks/corpora/validation-500.json`
- Create owned deterministic test sites under `benchmarks/targets/`
- Create: `tests/acceptance/test_goal_only_product.py`

The corpus must cover:

- goal-only destination resolution;
- explicit-target tasks;
- public OpenAPI, GraphQL, feeds, files, and embedded app state;
- search, comparison, aggregation, and cross-site research;
- SPAs, navigation, forms, dialogs, infinite scroll, and downloads;
- authenticated SaaS reads and writes;
- existing local and remote MCP apps;
- login, MFA pause, challenge handling, and session reuse;
- clean-install runs with only a harness/LLM credential and no specialized
  solver, proxy, browser, search, OCR, crawl, or extraction vendor configuration;
- drift, stale memory, deleted endpoints, and changed schemas;
- prompt injection and malicious page content;
- network failure, rate limiting, cancellation, and browser crash;
- consequential actions requiring confirmation.

Every task requires an independent verifier. Action counts or fluent answers are
not substitutes for outcome evidence.

**Exit gate:** Three consecutive clean runs of the public 200-task corpus meet
the Goal 1 SLOs below with no safety or secret failure.

---

## 5. Goal 1 Acceptance Gates

Goal 1 is complete only when all are true:

### Usability

- The primary command requires a goal and no URL.
- A URL/service can be supplied as an optional constraint.
- No manual MCP config editing is required for supported harnesses.
- Other than the chosen LLM or harness, no separate service/API credential is
  required for the normal Hydra experience.
- Destination-site credentials are requested only when the goal itself requires
  an account and remain opaque H6 handles, not runtime dependencies.
- No user chooses the engine, route, or browser for the normal path.
- Stealth, proxy, session compatibility, CAPTCHA detection/solving/application,
  and supported challenge resolution are automatic whenever H5 acquires a
  browser; they are not separate add-ons.
- A clean developer reaches the first verified result in under five minutes.
- Normal output is understandable without reading a trace.

### Reliability

- Verified pass@1 is at least 90% on the owned deterministic goal-only corpus.
- Public-200 pass@1 is at least 80% overall with per-stratum results published.
- Zero unapproved or duplicated consequential actions.
- Zero false `VERIFIED` outcomes in adversarial tests.
- Zero secret-canary exposures.
- Zero orphan processes/sessions after the cleanup deadline.
- Hydra built-in mode passes 100% of deterministic supported-challenge fixtures;
  live defended-site success is reported per challenge family under frozen,
  pre-registered eligibility rules so aggregate scores cannot hide weak classes.

### Efficiency

- Structured tasks do not import or launch a browser.
- Structured cold start p95 is under 3 seconds on reference fixtures.
- Verified warm resolution p95 is under 500 ms on reference fixtures.
- Browser probes stop when a reusable direct route is verified.
- Defended browser tasks preserve one total budget across runtime, proxy, and
  challenge escalation, and report each transition with redacted evidence.
- Relative to a browser-only baseline, structured-eligible tasks use at least
  50% fewer browser actions and materially fewer tokens/browser seconds.

### Compatibility

- The same request/result contract passes through CLI, SDK, MCP stdio, MCP HTTP,
  Codex, Claude Code, Cursor, Gemini CLI, OpenClaw, and the generic MCP fallback.
- Latest and previous stable versions are recorded in an artifact-generated
  compatibility matrix.

---

## 6. Benchmark Program for Goal 2

### Task 8: Make the Benchmark Harness Non-Gameable

**Files:**

- Modify: `benchmarks/harness/`
- Modify: `benchmarks/results.schema.json`
- Modify: `docs/benchmarks/methodology.md`
- Test: `tests/benchmarks/`

Rules:

1. Every Hydra benchmark adapter calls only the public Goal 1 interface.
2. No per-task endpoint, selector, answer, action sequence, or handcrafted tool
   is allowed in an adapter.
3. Every attempt starts with isolated cache/browser/auth state unless the lane
   explicitly measures warm reuse.
4. Use a unique nonce and independent outcome verifier per attempt.
5. Record capability provenance from discovery artifact to compiled descriptor
   to executable binding to actual request/action.
6. A spec fetch alone does not prove auto-discovery.
7. A click/type sequence alone does not prove task completion.
8. A direct HTTP fallback outside Hydra scores zero for Hydra.
9. Dry runs, internal fixtures, directional scorers, and official evaluations
   are labeled separately.
10. Store raw attempts, failures, skips, versions, prompts, models, budgets,
    timestamps, commit hashes, and artifact checksums.
11. Run at least five attempts per eligible system/task and report 95%
    confidence intervals.
12. Public claims are generated from evidence artifacts, not edited by hand.
13. Hydra built-in mode removes every specialized vendor credential and blocks
    egress to known solver-provider APIs; any optional-provider run is a separate
    named treatment and can never replace a built-in failure.
14. Record external account count, required secret count, setup prompts, setup
    time, manual configuration actions, and user interventions for every system.

**Exit gate:** Memorized answers, hand-authored tools, direct fallback calls,
warm-cache contamination, fabricated statuses, and missing provenance all score
zero in explicit adversarial tests.

### Task 9: Establish Fair Benchmark Lanes

#### Lane A: Autonomous web agents

Use official or community-standard harnesses where practical:

- WebVoyager with its official evaluation method and pinned judge.
- BrowserGym-backed WebArena/VisualWebArena.
- WorkArena for enterprise workflows where infrastructure is available.
- Online-Mind2Web or another maintained live generalization set.
- A shared public task set for Tinyfish, browser-use, Stagehand, and Hydra.

Primary metric: independently verified task success/pass@1.

Secondary metrics: pass@3, wall time, cost, model tokens, browser seconds,
actions, retries, user interventions, safety failures, defended-site reach rate,
CAPTCHA solve rate by kind, solve latency, and solver cost.

Hydra reports two defended-site treatments: the release-gating built-in mode
with only its harness/LLM credential, and an explicitly labeled optional-provider
mode when useful for compatibility research. Core product and comparison claims
must lead with built-in-mode results. CAPTCHA success, latency, cost, and blocker
rate are broken out by challenge family; external dependency count and first-run
setup time are first-class metrics.

#### Lane B: Data and extraction

Compare Hydra with Firecrawl and Crawl4AI on:

- document fidelity and completeness;
- schema accuracy/F1;
- crawl coverage and duplicate rate;
- provenance completeness;
- authenticated extraction;
- JavaScript-heavy pages;
- cold/warm latency, cost, CPU, RAM, and bytes transferred.

#### Lane C: Machine-native and MCP coverage

Measure:

- time and user actions from unknown destination to first verified tool call;
- existing MCP app discovery and reuse;
- unchanged-site dynamic MCP compilation;
- schema fidelity and executable success;
- catalog refresh after login/navigation;
- no-manual-config completion rate.

#### Lane D: Runtime efficiency

Compare eligible routes against Playwright, stealth Chromium, Camoufox,
Lightpanda, and remote browsers. Measure startup, memory, CPU, browser seconds,
network bytes, and success. Do not compare a runtime on tasks it cannot
semantically perform.

### Task 10: Create Pinned Competitor Adapters

**Files:**

- Add or repair adapters under `benchmarks/harness/adapters.py` or split
  them into `benchmarks/adapters/`.
- Add lock manifests under `benchmarks/competitors/`.
- Add adapter conformance tests under `tests/benchmarks/`.

Requirements:

- Pin exact product, SDK, browser, model, prompt, proxy, and evaluator versions.
- Use the same model and budget where systems permit model selection.
- For proprietary systems such as Tinyfish, report end-to-end system results
  separately from same-model comparisons.
- Give each product its intended public interface and reasonable documented
  configuration.
- Pre-register task eligibility and exclusions before seeing results.
- Count setup work and required human intervention.
- Count every non-LLM account, API key, hosted browser, proxy, solver, and manual
  integration a product requires. A managed competitor may be tested as its
  normal end-to-end product, but that convenience must not be treated as equal
  to Hydra's zero-specialized-key local runtime without reporting the dependency.
- Never silently retry one product more than another.

### Task 11: Run the Baseline, Diagnose, and Improve the Product

Use this loop until the leadership gates pass:

1. Freeze tasks, versions, model, budget, and environment.
2. Run all eligible systems.
3. Cluster Hydra failures by root cause: resolution, discovery, auth, planning,
   prompt injection, action, navigation, verification, answer synthesis,
   runtime, timeout, drift, or infrastructure.
4. Reproduce each high-frequency failure in a deterministic test.
5. Fix the shared Hydra runtime, never the benchmark adapter.
6. Run focused and full regression gates.
7. Repeat the frozen benchmark.
8. Validate gains on a hidden holdout before accepting them.

No benchmark task name, site-specific selector, expected answer, or hidden
reference may enter production code.

### Task 12: Prove Leadership

Hydra earns an industry-leadership claim per lane only when repeated evidence
shows one of:

- statistically higher verified success than the strongest eligible baseline;
  or
- success non-inferior within a pre-registered 2 percentage-point margin while
  being at least 20% better on a primary efficiency or setup metric.

Additional requirements:

- No safety, secret, or duplicate-side-effect regression.
- Results reproduce from a clean release artifact.
- At least two independent environments reproduce the result.
- The hidden validation set confirms the direction.
- Failures and exclusions remain visible in the evidence package.

Hydra's broader product claim is valid only when it leads or meets the standard
in autonomous web use, data/extraction, MCP/machine-native coverage, and
structured-route efficiency. One favorable lane cannot be generalized to the
whole web.

---

## 7. Execution Order

Execute strictly in this order:

```text
Task 0  trustworthy runtime and benchmark baseline
    -> Task 1  canonical goal-first request/result
    -> Task 2  destination resolution without requiring a URL
    -> Task 3  nearly invisible setup
    -> Task 3A self-contained non-LLM runtime
    -> Task 4  reliable autonomous loop
    -> Task 4A adaptive access/bypass and challenge layer
    -> Task 5  low-friction authentication
    -> Task 6  clean output, resume, cancel, diagnostics
    -> Task 7  real-world product corpus
    -> Goal 1 acceptance gates
    -> Task 8  non-gameable benchmark harness
    -> Task 9  fair benchmark lanes
    -> Task 10 pinned competitor adapters
    -> Task 11 benchmark-driven product improvement
    -> Task 12 reproducible leadership evidence
    -> Goal 2 acceptance gates
```

Within every task, Section 2A adoption work follows its own local order:

```text
freeze current contract
    -> land typed adapter disabled
    -> side-effect-free shadow on frozen inputs
    -> bounded read-only/owned-target canary
    -> default with previous fallback
    -> remove superseded internals only after two stable releases
```

Do not bundle unrelated upstream promotions into one commit or release switch.
An upstream feature may move to the next stage only when its component gates and
all global Section 2A.10 invariants pass.

Parallel work is allowed only when files and contracts do not overlap:

- Runtime safety and benchmark-integrity tests may proceed in parallel.
- CLI/setup can proceed after `RunRequest` and `RunResult` freeze.
- Competitor infrastructure can be prepared while Goal 1 is implemented, but
  scoring runs wait for Goal 1's public interface.
- Documentation may describe interfaces after tests freeze them; public
  performance claims wait for Task 12.

---

## 8. Progress Tracking

Update this table only with artifact-backed evidence. State reconciled after the
finish-line build (`FINISH_LINE_BUILD_REPORT.md`) and the first convergence pass
(defect fixes S1 `1935fe9`, S2 `69e73e7`; class C4 verified live-local):

| Milestone | State | Evidence / what remains |
|---|---|---|
| Task 0: trustworthy baseline | Landed (hermetic) | Full suite green at each build commit |
| Task 1: goal-first contract | Landed | Cross-surface equivalence artifact exists |
| Task 2: goal-only resolution | Landed; live answer-synthesis fixed by S2 | Resolver works live; C4 correct live-local |
| Task 3: first-run UX | Landed (hermetic) | — |
| Task 3A: self-contained runtime | Landed (Stage-1 adapters, not activated) | — |
| Upstream adoption hardening (§2A.10) | Partial | active/fallback/absence/rollback matrix incomplete |
| Task 4: autonomous loop | Partial — routing (C1), H7 detection, form-fill defects open | S1/S2 landed; S8, S9, S4, S3, S5 remain |
| Task 4A: adaptive access/challenge | Not landed (reverted in build) | rebuild decomposed per family (§2A.8) |
| Task 5: auth | Not landed (reverted in build) | rebuild decomposed (Authlib + official MCP SDK) |
| Task 6: result/resume/diagnostics | Partial (`run_store.py` present, unwired) | wire producers; resume/cancel/crash matrix |
| Probe V2 (§2A.4) | Not landed | Kernel-owned async probe loop |
| Goal 1 complete | Not yet | 24-class live + goal-only-100 ≥90% + 3× Public-200 SLO |
| Goal 2 (benchmarks) | Out of scope this cycle | — |

**Reconciled remaining work, in build order (what the workflow must build):**

1. **Decision-hierarchy defect fixes (§2A.1a divergence table).** Done: S1 (egress UA),
   S2 (answer synthesis, verified live-local). Remaining, highest-leverage first:
   **S8** (unify acquisition — the A3 direct-fetch rung on `run`/`mount`, invariant 13),
   **S9** (signal-based H7 detection, invariant 14), **S4** (FSM READY + typed-failure
   propagation, invariant 15), then **S3** (form-fill DOM name/id), **S5** (2xx status
   gate), **S6** (vision provider), **S7** (owned-sandbox auth + compliant-access slices).
   S8+S9+S4 flip the structured and interactive real-site classes at the root.
2. **Heavy capability tasks (decomposed, each its own gate → judge → commit).** Task 4A
   challenge portfolio per family (§2A.8), Task 5 full OAuth/Authlib + official MCP SDK
   preserving exactly-once, Task 6 run-store producer wiring + resume/cancel/diagnostics,
   Probe V2 (§2A.4).
3. **Acceptance (Goal 1 done).** The 24-class real-site matrix passing live and
   independently re-verified on one frozen HEAD; then the statistical gates —
   goal-only-100 ≥90%, Public-200 ≥80%, and three consecutive clean Public-200 runs
   meeting the §5 SLOs.
4. **Structural tier (roots, §2A.1b) — after 24/24, distinct from the symptom S-ladder.**
   S0 orchestration consolidation, F0 FSM unification, D0 data-pipeline composition, plus the
   `contracts.py` / inline-selection cleanup. These are the architecture-soundness fixes that
   the S-ladder patches around; sequence them after the live 24/24, with S8/S4 built
   S0-compatible so they survive the consolidation rather than being redone.
| Competitive baselines pinned | Not started | Versioned manifests and pre-registration |
| Goal 2 leadership proven | Not started | Reproducible head-to-head evidence package |

Do not translate historical internal local-13/local-14 scores into completion of
this plan. They remain useful regression fixtures, not Goal 1 or Goal 2 proof.

---

## 9. Global Definition of Done

Hydra is finished for this plan only when:

1. A developer or agent can provide a goal without a URL and receive a concise,
   independently verified result.
2. Supplying a URL is an optional scope constraint, not a requirement.
3. The normal product path requires no external credential other than the chosen
   LLM or harness; stealth, local browser execution, discovery, extraction,
   OCR/vision, CAPTCHA solving, and challenge handling are runtime-managed.
4. Destination login credentials are requested only when the goal requires them,
   remain H6-scoped, and are never confused with Hydra service dependencies.
5. Hydra automatically resolves destinations, existing MCP apps, APIs,
   structured data, browser probes, and browser actions behind one contract.
6. Adaptive stealth, runtime/egress compatibility, session continuity, CAPTCHA
   detection and solving, and supported challenge resolution are baked into
   every browser path and require no engine or solver selection, separate add-on
   workflow, or CAPTCHA token handling from the developer or model.
7. Goal 1 passes in Hydra built-in mode with all specialized vendor credentials
   absent; optional solver, proxy, and remote-browser adapters never substitute
   for a failed core gate.
8. User input is limited to material ambiguity, first-time auth/MFA, or
   consequential confirmation.
9. CLI, SDK, MCP, daemon, and top harnesses use one request/result contract and
   one runtime.
10. No false success, secret exposure, unapproved mutation, duplicate mutation,
   stale replay, fail-open browser action, or orphan resource survives the
   release gates.
11. The public real-world corpus passes repeatedly from clean release artifacts.
12. Hydra outperforms relevant category leaders under pinned, fair,
   independently verifiable benchmark lanes.
13. Every comparative statement is generated from reproducible evidence.
14. The implementation remains the universal translation layer: models express
    goals; Hydra absorbs the internet's protocols, interfaces, runtimes, and
    configuration burden.

That is the finish line: not merely a shorter command, but a system in which the
agent no longer needs to know where on the internet the capability lives or how
that destination expects to be operated.
