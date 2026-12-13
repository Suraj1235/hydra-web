# Hydra vs browser-use vs Lightpanda vs Firecrawl — Factual Comparison

> **Scope:** Architecture, function, and logic comparison across four systems in the
> agent-computer interface and browser-automation category. Cells are marked
> **yes / partial / no** with a short note. Superiority claims require measurement;
> see [docs/benchmarks/methodology.md](benchmarks/methodology.md) for the
> reproducible harness that generates the numbers. No claim of "better/best/fastest"
> appears in this document as a stated fact.
> The capability-led strategy for beating category tools without copying them is
> described in [Hydra as a Web Capability Compiler](capability-compiler.md).
>
> **Last updated:** 2026-06-14  
> **Hydra version:** early beta (pre-1.0)

---

## 1. System Summaries

| System | Primary category | License | Stars (approx, 2026-06) |
|--------|-----------------|---------|------------------------|
| **Hydra** | Open Agent–Computer Interface: compiles any website into typed, callable tools for any LLM | AGPL-3.0-only | early beta |
| **browser-use** | LLM-driven agentic browser automation | MIT | ~98k |
| **Lightpanda** | Lightweight, fast headless browser runtime (CDP-compatible, AI/automation focus) | AGPL-3.0 | ~21k |
| **Firecrawl** | Web-to-LLM-ready data: scrape to markdown, structured extract, crawl/map at scale | AGPL-3.0 | — |

Sources: [browser-use GitHub](https://github.com/browser-use/browser-use),
[Lightpanda GitHub](https://github.com/lightpanda-io/browser),
[Firecrawl GitHub](https://github.com/mendableai/firecrawl),
Hydra repo: [github.com/Suraj1235/Hydra-aci](https://github.com/Suraj1235/Hydra-aci).

---

## 2. Capability Matrix

Rows are capabilities. Columns are the four systems.
Cells use: **yes** = capability is implemented and documented, **partial** = exists but incomplete or with significant caveats, **no** = not implemented.

### 2.1 Data Extraction

| Capability | Hydra | browser-use | Lightpanda | Firecrawl |
|-----------|-------|-------------|------------|-----------|
| Single-page markdown output | yes (beta) - `sdk.scrape()` returns AXTree-outline `markdown` and flowing `prose` markdown formats | partial — agent returns LLM prose unless `output_model_schema` is set | yes — `markdown` MCP tool + native markdown conversion built into browser binary | yes — `POST /v1/scrape` with `formats: ["markdown"]`; clean `only_main_content` mode |
| Prose Markdown (content-first, deduplicated) | yes — `to_prose_markdown()` on Head 2: headings (# / ## / ###), paragraphs, `[role: label]` inline markers, link `[text](url)`, list items; InlineTextBox children are collapsed so text is never duplicated; deduplication set prevents repeated ancestor text | partial — agent output is prose but is LLM-generated, not structurally extracted | yes — native markdown is the primary output; quality depends on the Zig DOM renderer | yes — server-side extraction via Fire Engine; clean prose output |
| Raw HTML output | yes (beta) - `sdk.scrape(formats=("html",))` returns page HTML | no — not a stated capability | no — no rendering engine; rendering is architecturally excluded | yes — `rawHtml` format in `/v1/scrape` |
| Page metadata (title, OG tags, canonical) | yes (beta) - `sdk.scrape(formats=("metadata",))` returns title, description, OG fields, canonical URL, and language | no | partial — structured data tool returns JSON-LD and OpenGraph only | yes — metadata object included in every scrape response |
| Links extraction (href collection) | yes (beta) - `sdk.scrape(formats=("links",))` returns anchor hrefs | no | yes — `links` MCP tool | yes — `links` format in `/v1/scrape` |
| Screenshot output | yes — `annotate_and_screenshot()` with visual bounding box annotation | partial — vision mode can observe screenshots; no direct screenshot export API | no — no graphical rendering layer; architecturally impossible | yes — `screenshot` format in `/v1/scrape` |
| Multi-page BFS crawl | yes (beta) - `sdk.crawl()` uses Head 1 parsed sitemap page URLs plus on-page href BFS with limit, depth, same-domain, include/exclude path filters, robots checks, rate limiting, depth-level concurrency, and optional H6 authenticated structured execution | no — must be orchestrated by the caller | no — no crawl primitive; caller implements BFS over raw CDP | yes — `POST /v1/crawl` with sitemap-assisted BFS, path filters, webhook events |
| Sitemap discovery and parsing | yes - Head 1 reads `robots.txt` sitemap hints, falls back to `/sitemap.xml`, parses `urlset` and one-level `sitemapindex` XML into bounded `sitemap_urls`, and feeds `sdk.map()` / `sdk.crawl()` | no | no | yes — sitemap-assisted crawl built into `/v1/crawl` |
| URL map / flat URL discovery | yes (beta) - `sdk.map()` returns sitemap-derived URLs without a browser, with a one-page link-harvest fallback | no | no | yes — `POST /v1/map` up to 100,000 URLs |
| Robots.txt compliance | yes — `RobotsPolicy` enforced in `BrowserEnclave.check_navigation_allowed()` | no — not a stated capability | yes — `--obey-robots` flag, singleflight cache (opt-in, Feb 2026) | yes — honored by default; `ignoreRobotsTxt` is enterprise-only override |
| Rate limiting | yes — `RateLimiter` in `BrowserEnclave` | no — not built in | no — not built in | yes — built in |

### 2.2 Structured Extraction

| Capability | Hydra | browser-use | Lightpanda | Firecrawl |
|-----------|-------|-------------|------------|-----------|
| Pydantic model → structured output | yes — `export_to_pydantic(target, model)` runs `JS_SEMANTIC_EXTRACT` against model fields | partial — `output_model_schema` accepts `BaseModel`; depends on LLM response fidelity | no | yes — `json_options.schema` accepts JSON schema in `/v1/scrape` |
| JSON schema → structured extraction | yes (beta) — `sdk.extract(schema=...)` supports Pydantic and JSON-schema dict paths, and can opt into H6 authenticated structured execution for scrape-backed extraction | no — no schema-driven extraction path | partial — `structuredData` LP command returns JSON-LD/OG only; no caller-defined schema | yes — `POST /v1/extract` (Beta) with JSON schema or prompt; multi-page wildcard experimental |
| DOM-RAG / semantic chunk retrieval | yes — `dom_rag_query()`: AXTree → markdown → chunk → SentenceTransformer embed → cosine rank; keyword fallback when torch absent | no | no — `semantic_tree` returns the full tree; no vector retrieval layer | no — LLM extraction runs over truncated page text; no RAG layer |
| Typed JIT tool generation from DOM | yes — Head 4 Schema Engine: AXTree + API schemas → typed tool descriptors, ≤100 + 5 builtins | no — action space is generic (click, type, scroll); LLM interprets per-site | no — CDP/MCP exposes generic actions; no site-specific schema compilation | no — no tool generation; data is returned, not compiled into callable tools |
| Network-inferred API schema extraction | yes — Head 3 Network Sniffer captures XHR/fetch; infers JSON schemas with multi-sample accumulation: fields seen in every sample marked required, fields seen in only some samples marked optional; request-body schema inferred from `post_data` (POST/PUT/PATCH); schemas merge across repeated calls; `get_accumulated_schema(method, path)` returns merged result | no | partial — request interception exists; no schema inference or tool generation | no |

### 2.3 Agentic Execution

| Capability | Hydra | browser-use | Lightpanda | Firecrawl |
|-----------|-------|-------------|------------|-----------|
| Multi-step agentic loop (goal → tool picks → execute → repeat) | yes (beta) — `sdk.run()` ships a multi-step loop (compile → policy picks → execute → refresh) with inter-step history and a done-signal; default policy = match-best-tool heuristic; `execute()` remains the single-step entry; parity vs browser-use is unbenchmarked | yes — perception (AXTree + vision) → LLM picks action → execute → repeat until done or `max_steps`; lifecycle hooks; large community; MIT open source | no — no orchestration loop; CDP/MCP tools must be driven by an external agent | partial — `POST /v1/agent` (FIRE-1) with autonomous research; opaque Spark models; ~150-200 row ceiling; Research Preview; not LLM-agnostic |
| Browser-as-probe decision layer | partial - `mount(..., probe="auto")` and `probe()` now classify direct capabilities, browser-action fallbacks, stable H2 route candidates, observed endpoints, stop reasons, and redaction-safe replay trace IDs before executing generated tools; live H5-driven observation-to-tool compilation remains WIP | no - primary product loop keeps the model in browser perception/action mode rather than compiling hidden surfaces into reusable typed tools | no - exposes browser/CDP primitives but does not decide when to stop browsing and emit site-specific tools | no - scrape/crawl/extract actions are request-scoped data operations, not a persistent capability compiler |
| Bring-your-own LLM / LLM-agnostic policy | yes — 8 first-class adapters (OpenAI, Anthropic, Gemini, Bedrock, LangChain, CrewAI, AutoGen, MCP); 3 experimental/unverified adapters also exist (Hermes, KimiClaw, AntiGravity — not recommended for production) | yes — any LangChain-compatible model; proprietary ChatBrowserUse optional | yes — MCP tools; caller chooses which LLM drives them | no — `/agent` endpoint uses proprietary Spark models only |
| Custom tool injection / hooks | partial — `_with_page` context manager enables composition; no decorator-style custom tool registration | yes — `@tools.action()` decorator; injectable `BrowserSession`, `CDPClient` by name; `on_step_start` / `on_step_end` hooks | no | partial — pre-scrape `actions` array (click/write/press/wait) per request; no persistent hook mechanism |
| Stateful multi-step browser session | yes — per-session Playwright context with TTL; `navigate()` and `refresh_schemas()` between steps | yes — `keep_alive` sessions; full tab/cookie/DOM state persists within session | partial — single process per page; no multi-tab BrowserContext equivalent; separate ports required for concurrency | yes — `POST /v2/scrape/{id}/interact` with NL or Playwright code per step; 10-min TTL; live view URL |
| Execution-trace replay | yes — Head 8 records redacted execution traces; `has_replay(domain)` checks existence; `get_replay_plan(domain, goal, min_similarity)` finds the best-matching trace using embedding cosine similarity (when sentence-transformers available) or token-overlap Jaccard fallback; returns a ready-to-replay action sequence, with redacted-argument plans falling back to live planning | no — open source path has no trace caching; cloud deterministic rerun is a different mechanism | no | no |
| Cache and repeat-visit speedup | yes — fingerprint-matched SQLite profiles skip browser launch + compilation; graded Jaccard drift detection (Jaccard ≥ tolerance threshold = minor change, not a cache bust) invalidates stale entries | no — no caching in open source path; cloud only | no — re-fetches and re-executes JS every call | partial — `maxAge`/`minAge` TTL cache; passive TTL only; no schema-drift detection |

### 2.4 API-First / Browser-Skip

| Capability | Hydra | browser-use | Lightpanda | Firecrawl |
|-----------|-------|-------------|------------|-----------|
| OpenAPI / Swagger spec discovery | yes — Head 1 probes well-known paths, root `Link` / HTML advertisements, AI-plugin manifests, and `llms.txt` / `llms-full.txt` references on every request | no — always renders through DOM | no — no API discovery layer | no — always routes through Playwright/Fire Engine |
| GraphQL introspection | yes — Head 1 fires introspection query concurrently and emits typed per-field tools for scalar, array, enum, and input-object variables | no | no | no |
| MCP manifest discovery | yes — Head 1 checks for MCP config on the target | no | no | no |
| Embedded app-data discovery | yes — Head 1 reads bounded/redacted Next.js `__NEXT_DATA__`, Next/React Flight chunks, Next build manifests, Nuxt payloads/state, Remix context, SvelteKit fetched JSON, Astro island props, Apollo/Relay caches, tRPC state, route manifests, and JSON-LD from root HTML, exposing local `static_data_query` tools | no | partial — JSON-LD/OG structured data only | partial — JSON-LD/metadata extraction through scrape output |
| Skip browser for API-backed pages | yes (beta) — when a spec or app-data payload is found, Head 1 emits typed tools without DOM compilation; `ActionExecutor._api_call()` bypasses browser via `httpx`, while `static_data_query` reads local payloads; API-first execution handles parameterless tools and deterministic schema-aware required args bound from the goal | no — always renders through Chrome/CDP; API-first routing is not a design goal | no — always instantiates DOM+JS environment | no — always routes through Playwright/Fire Engine; self-hosted falls back to plain Playwright |

### 2.5 Browser Runtime

| Capability | Hydra | browser-use | Lightpanda | Firecrawl |
|-----------|-------|-------------|------------|-----------|
| Default browser backend | Playwright + Chromium | Playwright; CDP daemon from v0.12.3 (~50ms command latency) | Zig-native: libcurl + custom Zig DOM + V8 via zig-js-runtime; no graphical rendering | Playwright (cloud: Fire Engine with anti-bot layer) |
| CDP-remote / bring-your-own browser | yes — `cdp_url` param wired in `enclave.py`; Browserbase integration present | yes — CDP daemon default from v0.12.3; any CDP-compatible browser | yes — CDP server on port 9222; Puppeteer and Playwright compatible | no |
| Lightpanda backend | partial — `browser_backend="lightpanda"` wired in `enclave.py`; connects over CDP to `config.lightpanda_url`; falls back to Chromium with a warning if no URL is set; not yet benchmarked end-to-end | no | yes — this IS Lightpanda | no |
| Patchright / Camoufox backend | partial — `browser_backend="patchright"` swaps the Playwright instance for Patchright's patched `async_playwright` (skips Hydra's JS init scripts to avoid double-patching); `browser_backend="camoufox"` detects the package but logs that `AsyncCamoufox()` should be called directly; both fall back to Chromium+scripts when the package is not installed (optional/when installed) | no | no | no |
| Browserbase (cloud browser) integration | yes — wired in `BrowserEnclave.start()` | no (open source) | yes — wss cloud endpoints (euwest, US-West) | no |
| Memory footprint at scale | depends on Chromium usage; API-first path avoids browser | Chrome-based; open-source path requires one Chrome per agent; ~2GB peak for 25 parallel tasks per Lightpanda benchmark | 16x lower peak memory than Chrome on 933-page benchmark (AWS m5.large); 123MB vs 2GB peak [Lightpanda benchmark](https://github.com/lightpanda-io/demo/blob/main/BENCHMARKS.md) | cloud-managed; self-hosted plain Playwright |
| Windows native support | yes — Python + Playwright on Windows | yes | no — Linux x86_64/arm64 only; WSL2 workaround required | yes (cloud API); self-host requires Docker |

### 2.6 Authentication and Security

| Capability | Hydra | browser-use | Lightpanda | Firecrawl |
|-----------|-------|-------------|------------|-----------|
| Encrypted credential storage | yes — Head 6 AES-256-GCM with per-secret nonces; key identity stored as HMAC-SHA256 `key_id` so a wrong key raises `VaultKeyMismatchError` immediately; `key_version` counter incremented on every rotation; `rotate_key()` re-encrypts all secrets and cookies atomically; secrets typed directly into page fields and redacted from returned traces/replay archives (never in LLM context or logs) | partial — browser profile persistence (cookies/localStorage); no encryption at rest noted | no — no credential management; tokens/cookies supplied externally each run | partial — browser profile persistence; cookies in localStorage; single concurrent writer |
| Passphrase-derived key (KDF) | yes — `SecurityVault.from_passphrase()` derives a 32-byte AES key using stdlib `hashlib.scrypt` (N=16384, r=8, p=1 — RFC 7914 interactive minimum; overridable via `HYDRA_VAULT_SCRYPT_N`); persists the 32-byte random salt alongside the vault file; passphrase is NEVER written to disk | no | no | no |
| OS keychain integration | partial — `use_keychain=True` stores/loads the vault key via the `keyring` package when installed; falls back gracefully to env-var/manual key management when `keyring` is absent (optional/when installed) | no | no | no |
| HITL challenge handling (CAPTCHA, MFA) | partial — Head 7 detects reCAPTCHA v2/v3, hCaptcha, Cloudflare Turnstile, MFA/OTP prompts, and 3DS gates; automated solving gated behind `HYDRA_AUTHORIZED_USE`; token injection into page DOM uses Playwright evaluate with token passed as an argument (not string-interpolated), guarding against XSS-style breakout; iterates all ___grecaptcha_cfg.clients for reCAPTCHA callback | yes (open source) — HITL pause/resume; TOTP secrets; Agent Mail (cloud); 1Password (cloud) | no — Web Bot Auth (cryptographic bot identity) for compliant sites only; no CAPTCHA solving | partial — stateful interact session can include human steps; no dedicated CAPTCHA solving path in open source |
| Human-paced input (bot-detection reliability) | yes — Head 5 Camouflage: Bézier mouse, WPM-based typing with organic variance, Perlin-noise scroll; ON by default | partial — some human-like pacing; aggressive stealth (fingerprinting, proxies) is cloud-only | no — rapid CDP sequences have no built-in pacing | partial — Fire Engine (anti-bot) is cloud-only; self-hosted plain Playwright |
| Stealth / fingerprint evasion | partial — canvas noise injection (per-session XOR key applied to last pixels of `getImageData`/`toDataURL`); WebGL vendor/renderer spoofing from a pool of real GPU profiles; AudioContext `getFloatFrequencyData` noise; WebRTC STUN-leak prevention (TURN-only ICE filter); navigator `hardwareConcurrency`/`deviceMemory` randomisation; screen metric spoofing; plugin/mimeType consistency; `Function.prototype.toString` patching to hide patches; all derived from a per-session seed so values are internally consistent; aggressive evasion is off by default | partial — open source: basic pacing; cloud: stealth fingerprinting + residential proxies (195+ countries) | partial — Web Bot Auth for participating sites; blocked by Google in some cases | partial — Fire Engine cloud layer claims 96% coverage; self-hosted: none |

### 2.7 Developer Integration

| Capability | Hydra | browser-use | Lightpanda | Firecrawl |
|-----------|-------|-------------|------------|-----------|
| Native MCP server | yes — `python -m hydra_aci.mcp_server`; works with Claude Desktop, Cursor, Windsurf without cloud subscription | no (open source) — MCP endpoint is cloud-only | yes — MCP server built into binary (10 tools: goto, markdown, links, evaluate, semantic_tree, interactiveElements, structuredData, click, fill, scroll); added Mar 2026 | yes — `firecrawl-mcp-server` official package; integrates with Claude, Cursor |
| REST API | no — Python SDK and MCP stdio; no HTTP REST surface | no | no — CDP (port 9222) and MCP only | yes — full REST API (`/v1/scrape`, `/v1/crawl`, `/v1/extract`, etc.) |
| Python SDK | yes | yes | no (CDP/Playwright wrapper required) | yes |
| LangChain integration | yes — `export_to_langchain(target)` returns `Document`; `export_dynamic_tools()` returns `StructuredTool` wrappers | yes — LangChain-compatible by design | no (CDP adapter required) | yes — community SDK |
| SDKs (non-Python) | no | no | no | yes — Node.js, Java, Elixir, Rust, Go (community) |

---

## 3. Head → Category Edge Table

Each of Hydra's 8 Heads maps to one or more competitor categories that it is designed to address. This table describes the structural edge each head provides — measurable validation requires the benchmark harness.

| Head | Name | Addresses competitor category | Structural edge vs category |
|------|------|-------------------------------|----------------------------|
| H1 — Protocol Scout | API-first discovery | **Firecrawl** (scrape/crawl) + **Lightpanda** (runtime) + **browser-use** (agentic actions) | When an OpenAPI, GraphQL, MCP spec, or supported embedded app-data payload is discoverable, H1 emits typed tools without launching a browser. Next.js, Next/React Flight chunks, Next build manifests, Nuxt, Remix, SvelteKit fetched JSON, Astro island props, Apollo/Relay caches, tRPC state, route manifests, and JSON-LD become local `static_data_query` tools. Firecrawl and browser-use always route through a browser runtime. Lightpanda instantiates a full DOM+JS environment even for API-backed pages. H1's API-first skip is a measurable latency and resource hypothesis. |
| H2 — AXTree Compiler | **Firecrawl** (markdown output) + **Lightpanda** (semantic tree) | Three-tier extraction path: (1) `page.accessibility.snapshot()` (legacy/mock compat), (2) `page.locator('body').aria_snapshot()` (Playwright ≥ 1.46; YAML parsed via PyYAML when available, with a line-by-line fallback), (3) CDP `Accessibility.getFullAXTree` with `asyncio.wait_for` timeout. `to_prose_markdown()` produces deduplicated, flowing prose Markdown (headings, links, list items, inline control markers) that reduces token count vs the raw AXTree outline. `to_markdown(fit=True)` applies token-budget pruning. Lightpanda's `semantic_tree` returns the full tree (can exceed LLM context on large pages). Firecrawl's markdown is produced server-side through Fire Engine. |
| H3 — Network Sniffer | **browser-use** (agentic actions) + **Firecrawl** (extraction) | Observes XHR/fetch traffic and infers JSON schemas for undocumented endpoints. Multi-sample accumulation: each new observation for a `(method, path)` key is merged — fields present in every sample are required, fields seen in only some are optional. Request-body schema is inferred from `post_data` for POST/PUT/PATCH; response schema is stored as metadata only (not mixed into input parameters). `get_accumulated_schema()` exposes the merged schema and sample count. browser-use does not intercept network traffic for schema inference. Firecrawl does not infer API schemas. |
| H4 — Schema Engine | **browser-use** (agentic actions) + **Lightpanda** (runtime) | Compiles per-site typed tool sets (e.g., `search_product(query: str) -> List[Product]`) instead of the generic action space (click, type, goto) that both browser-use and Lightpanda expose. Typed tools reduce LLM token burden and enable validated structured output without `output_model_schema` workarounds. |
| H5 — Camouflage | **Firecrawl** (Fire Engine, cloud-only) + **browser-use** (cloud-only stealth) | Bézier mouse, WPM typing, Perlin-noise scroll ON by default. Fingerprint evasion (canvas, WebGL, AudioContext, WebRTC, navigator HW, screen) implemented in `enclave.py` via per-session seeded JS init scripts; all derived values are internally consistent within a session. Optional patchright backend (swaps Playwright instance; skips Hydra's scripts to avoid double-patching) and camoufox detection available when the respective packages are installed. browser-use and Firecrawl both require cloud tiers for aggressive stealth. Hydra's evasion reduces (but does not eliminate) bot-detection risk — aggressive evasion is gated off by default. |
| H6 — Security Vault | **browser-use** (profile persistence) + **Firecrawl** (profile persistence) + **Lightpanda** (no auth layer) | AES-256-GCM encryption with per-secret nonces. scrypt KDF (`from_passphrase()`, stdlib `hashlib.scrypt`, RFC 7914 parameters) so human passphrases produce 256-bit keys without a separate dependency. HMAC-SHA256 `key_id` prevents silent wrong-key decryption; `key_version` counter enables audit logging. `rotate_key()` re-encrypts all secrets and cookies atomically under a new key. Optional OS keychain integration via `keyring` package (`use_keychain=True`; graceful fallback when absent). Secrets are typed directly into the target page field (via Camouflage human_type or element.evaluate fallback), never in LLM context, returned traces, replay archives, or logs. Browser-backed direct API calls can borrow applicable cookies through H6 at execution time without copying Cookie values into tool schemas or traces. `scrape`, `crawl`, and `extract` can also opt into a domain-locked H6 `RequestSigner` for authenticated structured execution, with signer-owned redaction before results leave the SDK. browser-use and Firecrawl store session state as browser cookies/localStorage without stated encryption at rest. |
| H7 — HITL Router | **browser-use** (HITL) + **Firecrawl** (interact session) | Detects reCAPTCHA v2/v3 (including script-only v3), hCaptcha, Cloudflare Turnstile, MFA/OTP inputs, and 3DS iframes. HITL pause + human resolution by default; automated solving gated. Token injection uses Playwright evaluate with token as an argument (not string-interpolated), preventing breakout. reCAPTCHA callback iterates all ___grecaptcha_cfg.clients entries. browser-use's HITL exists in open source; automated TOTP and 1Password are cloud features. Firecrawl's interact session is cloud-only. |
| H8 — Knowledge Archive | **Firecrawl** (maxAge cache, no drift detection) + **browser-use** (cloud-only deterministic rerun) | SQLite per-domain profiles with SHA-256 structural fingerprint + graded Jaccard drift (minor attribute changes below the tolerance threshold do not bust the cache). Trace-replay: `get_replay_plan(domain, goal)` finds the best-matching successful redacted trace using sentence-transformer cosine similarity (when installed; optional) or token-overlap Jaccard fallback, returning a ready-to-replay action sequence when arguments are replay-safe. Redacted-argument plans fall back to live planning instead of executing placeholders. ANN acceleration optional: faiss (highest priority) → sqlite_vec → sqlite_vss → brute-force numpy; all paths fall back gracefully. `has_replay(domain)` is a cheap existence check. Firecrawl's cache is passive TTL only with no layout-drift alerting. browser-use's deterministic rerun (cloud-only) generates a Python script; Hydra's replay is not cloud-gated. |

H3 safety note: request-body schemas are retained for tool generation, but raw captured
`post_data` is replaced with `[REDACTED]` before endpoint metadata is exposed or
archived. This keeps network-inferred tools useful without turning the archive into a
request-body secret sink.

---

## 4. Where Hydra Does NOT Win / Category Mismatches

This section is a candid assessment of areas where Hydra's design makes it a category mismatch or where it is clearly behind a competitor's shipping capabilities.

### 4.1 Raw Browser Runtime Performance vs. Lightpanda

Lightpanda is a purpose-built headless browser written in Zig with explicit per-arena memory management and no graphical rendering layer. Its published benchmark (25 parallel tasks, 933 real JS-dependent pages, AWS m5.large) shows **16x lower peak memory than Chrome** and **~9x faster wall-clock time** ([source](https://lightpanda.io/blog/posts/from-local-to-real-world-benchmarks)).

Hydra's browser runtime is Playwright + Chromium. When Hydra falls through to the DOM path — because no API spec was found and no cache hit existed — it inherits Chrome's memory and startup overhead. **Hydra will not out-perform Lightpanda as a raw browser runtime.** Hydra's honest latency and memory edge applies only on the API-first skip path (H1 serves the request without launching a browser) and on warm cache hits (H8 skips browser launch + compilation entirely). These are distinct scenarios, not a general claim.

The Lightpanda backend in `enclave.py` is implemented: with `browser_backend="lightpanda"` and a configured `lightpanda_url`, Hydra connects over CDP to a Lightpanda instance (falling back to Chromium with a warning if no URL is set). However, this path has not yet been benchmarked end-to-end against a live Lightpanda instance, so no runtime-efficiency comparison between Hydra and Lightpanda is valid yet.

### 4.2 Multi-Step Agentic Loop vs. browser-use

browser-use ships a production-grade, multi-step perception-action loop with a large, active community (tens of thousands of GitHub stars), lifecycle hooks, vision fallback, and a Rust-backed beta agent. It reports strong pass@1 results on its own published task benchmark. (Specific figures are intentionally omitted here pending our own head-to-head run; see the benchmark methodology.)

Hydra's `execute()` is **single-step** (one tool selected and fired per call). Hydra also ships `sdk.run()` — an LLM-agnostic multi-step loop (compile tools → policy selects → execute → refresh) with a bring-your-own-policy abstraction, inter-step history, and a done-signal convention (default policy = the match-best-tool heuristic). What remains **unproven is parity**: `sdk.run()` has not been benchmarked on a browser-use-style task suite, so we make no claim that Hydra matches browser-use for multi-step agentic task completion until those numbers exist.

### 4.3 Firecrawl-Style Data Pipeline Parity

Firecrawl ships `scrape`, `crawl`, `map`, `extract`, `search`, `interact`, and `/agent` as a unified REST API with one credential, production robots.txt compliance, webhook callbacks, WebSocket streaming, and multi-language SDKs. Hydra now exposes beta `sdk.scrape()`, `sdk.crawl()`, `sdk.map()`, and `sdk.extract()` methods, including sitemap-assisted crawl and map flows. The newest difference is that Hydra's data API can reuse H6-scoped credentials locally through `authenticated=True`, which points toward authenticated action-plus-extraction rather than a read-only crawl surface. Remaining gaps are an HTTP REST surface, hosted worker/webhook lifecycle, search endpoint, and Firecrawl-style interact session packaging.

### 4.4 Lightpanda's Native MCP Tools vs. Hydra's JIT Tools

Lightpanda's MCP server (built into the binary, 10 tools) is immediately usable via any MCP client with zero Python dependency. Hydra's MCP server requires Python + Playwright + Chromium. On resource-constrained servers where the goal is simple page retrieval (markdown, links), Lightpanda's binary is lighter than Hydra's stack.

### 4.5 browser-use Custom Tool Ecosystem

browser-use's `@tools.action()` decorator, injectable `BrowserSession`/`CDPClient` primitives, and full `on_step_start`/`on_step_end` hook system make it straightforward for the community to build and share custom tools. Hydra has no equivalent decorator API. Community extensibility for custom browser actions is an area where browser-use has a meaningful head start.

### 4.6 Firecrawl Anti-Bot Coverage at Scale

Firecrawl's cloud Fire Engine is self-reported at 96% site coverage with IP rotation and stealth fingerprinting. For applications where reaching protected sites at scale is the primary requirement, Firecrawl's cloud tier or browser-use's cloud offering may be more appropriate than self-hosted Hydra. Hydra's Camouflage (H5) reduces bot-detection risk with canvas/WebGL/AudioContext/WebRTC evasion and optional patchright/camoufox integration, but does not provide residential proxy rotation or the hardened fingerprinting that dedicated anti-bot services offer. The gap is reduced but not closed.

### 4.7 Fingerprint Evasion: Gated Default

Hydra's advanced fingerprint evasion (canvas noise, WebGL spoofing, AudioContext noise, WebRTC leak prevention, hardware/screen metric spoofing) is implemented and available but is off by default — it requires `browser_backend="chromium"` (the default) with the stealth scripts applied at context creation via `context.add_init_script()`, and the patchright/camoufox backends are only active when the respective packages are installed and the backend is explicitly configured. Callers operating in environments where bot-detection is a primary concern should confirm the stealth scripts are being injected by checking Enclave logs.

---

## 5. Benchmark Posture

No performance numbers appear in this document. The methodology for measuring Hydra against these systems — including task suite design, fairness constraints, result schema, and AI-usable coverage definitions — is specified in [docs/benchmarks/methodology.md](benchmarks/methodology.md). The local benchmark harness is runnable and emits `latest.json` / `REPORT.md` with pass@k, browser-launch, AI-usable coverage, no-browser usable coverage, and Hydra-vs-baseline lift fields. Result tables will be published only after live runs are completed with raw logs committed.

Capability claims in this document are sourced from:
- browser-use: [GitHub](https://github.com/browser-use/browser-use), [docs](https://docs.browser-use.com/llms-full.txt), [releases](https://github.com/browser-use/browser-use/releases), [benchmark post](https://browser-use.com/posts/ai-browser-agent-benchmark)
- Lightpanda: [GitHub](https://github.com/lightpanda-io/browser), [benchmark](https://github.com/lightpanda-io/demo/blob/main/BENCHMARKS.md), [blog](https://lightpanda.io/blog/), [architecture deep-dive](https://deepwiki.com/lightpanda-io/browser/5.1.1-cdp-architecture-and-integration)
- Firecrawl: [docs](https://docs.firecrawl.dev/introduction), [GitHub](https://github.com/mendableai/firecrawl), [self-hosting](https://deepwiki.com/mendableai/firecrawl/1.3-self-hosting)
- Hydra (self-audit): `hydra_aci/sdk.py`, `hydra_aci/enclave.py`, `hydra_aci/heads/head1_scout.py`, `hydra_aci/heads/head2_compiler.py`, `hydra_aci/heads/head3_sniffer.py`, `hydra_aci/heads/head5_camouflage.py`, `hydra_aci/heads/head6_vault.py`, `hydra_aci/heads/head7_router.py`, `hydra_aci/heads/head8_archive.py`, `hydra_aci/action_executor.py`

---

*This comparison is maintained by the Hydra project. If you find an error or outdated cell, please open an issue or pull request.*
