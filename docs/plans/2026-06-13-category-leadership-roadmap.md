# Category Leadership Roadmap — 2026-06-13

> **Purpose:** Identify the concrete capabilities Hydra must build or improve to credibly
> participate in each of the three categories defined by the competitive landscape:
> (1) Web-to-LLM data pipeline (Firecrawl category),
> (2) Agentic browser task completion (browser-use category),
> (3) Lightweight CDP runtime (Lightpanda category).
>
> **Effort scale:** S = 1–2 days, M = 3–7 days, L = 2–4 weeks
>
> **Session marker:** Items tagged `[THIS SESSION]` were intended for implementation in the
> session that produced this roadmap (2026-06-13). Items tagged `[REMAINS]` are follow-on
> work not yet started.

---

## Priority 0 — Table-Stakes Data API (Firecrawl category gap)

These four methods are the minimum surface needed for Hydra to be considered a usable
web-to-LLM data tool. Until they exist, callers must compose internal methods manually.

---

### P0-A: `sdk.scrape(target, formats, cdp_url)` [THIS SESSION]

**What:** Public single-page extraction method returning a dict with keys
`markdown`, `links`, `metadata`, and optionally `html`.

**Why:** `_with_page` + `compiler.to_markdown()` exist but are not assembled into a
single callable. Firecrawl's `/v1/scrape` is a table-stakes entry point for the category.

**Effort:** S

**Heads / files touched:**
- `hydra_aci/sdk.py` — add `scrape()` method
- `hydra_aci/heads/head2_compiler.py` — call `to_markdown()` for markdown format
- `hydra_aci/heads/head1_scout.py` — call `scout()` for metadata (title, og-tags, canonical)
- `hydra_aci/action_executor.py` — call `JS_EXTRACT_CONTENT` for links
- `hydra_aci/enclave.py` — `_with_page()` context manager used as-is

**Acceptance criteria:**
- `result["markdown"]` is a non-empty string for any publicly accessible HTML page
- `result["links"]` is a list of href strings found on the page
- `result["metadata"]` includes at minimum `title`, `url`, `status_code`
- `cdp_url=` param accepted and forwarded to `_with_page()`

**Gap note:** Raw `html` format requires adding JS innerText → outerHTML extraction;
`metadata` OG tags require JS extraction step. Both are P0 but straightforward.

---

### P0-B: `sdk.crawl(target, limit, max_depth, same_domain, formats)` [THIS SESSION]

**What:** BFS multi-page crawl seeded by Head 1 sitemap discovery + on-page href
collection, bounded by `limit` and `max_depth`, with robots.txt and rate-limiting
already in `BrowserEnclave`.

**Status:** Implemented. `sdk.crawl()` seeds BFS from Head 1 parsed
`sitemap_urls`, then expands via on-page hrefs with `limit`, `max_depth`,
same-domain filtering, include/exclude path globs, robots checks, rate limiting,
and bounded depth-level concurrency. Firecrawl's `/v1/crawl` remains the
category reference for hosted job lifecycle, webhooks, and REST packaging.

**Effort:** M

**Heads / files touched:**
- `hydra_aci/sdk.py` — add `crawl()` method
- `hydra_aci/heads/head1_scout.py` — complete sitemap XML fetch + parse into bounded `sitemap_urls`
- `hydra_aci/enclave.py` — reuse `check_navigation_allowed()` for robots + rate-limit per URL
- `hydra_aci/heads/head8_archive.py` — URL deduplication via existing fingerprint store; optional cache-hit skip

**Acceptance criteria:**
- Crawl returns a list of scrape dicts, one per visited page
- `limit=20` default is respected; crawl stops after `limit` pages
- `max_depth=2` default is respected; no page deeper than 2 hops from seed is visited
- `same_domain=True` default filters external links
- robots.txt disallowed paths are skipped; a `skipped_robots` count appears in the return value
- Sitemap XML is fetched and parsed if present; pages in the sitemap seed the BFS queue

**Gap note:** Crawl now normalizes and deduplicates URLs in-memory. Remaining
parity gaps are persistent crawl job state, webhook/callback reporting, REST
surface, and cache-aware skip decisions.

---

### P0-C: `sdk.extract(target, schema, prompt)` [THIS SESSION]

**What:** Unified dispatch: if `schema` is a `pydantic.BaseModel` subclass →
delegate to `export_to_pydantic()`; if `schema` is a `dict` (JSON Schema) →
route to `agentql_query` / `dom_rag_query`. Returns structured data.

**Why:** Both paths exist but there is no single entry point. Callers must know the
internal method names. Firecrawl's `/v1/extract` is the category reference.

**Effort:** S

**Heads / files touched:**
- `hydra_aci/sdk.py` — add `extract()` with `isinstance(schema, type) and issubclass(schema, BaseModel)` branch

**Acceptance criteria:**
- `await sdk.extract(target, MyModel)` returns a `MyModel` instance
- `await sdk.extract(target, {"type": "object", "properties": {...}})` returns a dict
- `prompt` parameter passed through to the extraction path when `schema` is a dict

---

### P0-D: `sdk.run(goal, target, max_steps, policy)` [THIS SESSION]

**What:** LLM-agnostic multi-step agentic loop: compile tools → `policy(goal, tools, history)`
picks `(tool_name, args)` → execute → `refresh_schemas()` → repeat until policy signals
done or `max_steps` reached. Returns a trace dict `{goal, target, steps: [...], final_result, done}`.

**Why:** `execute()` is single-step. browser-use's multi-step loop is its core differentiator.
`sdk.run()` is Hydra's answer, with the architectural distinction that tools are JIT-compiled
typed descriptors (Head 4) and the policy is bring-your-own.

**Effort:** M

**Heads / files touched:**
- `hydra_aci/sdk.py` — add `run()` method; define `Policy` protocol / callable signature
- `hydra_aci/heads/head4_schema.py` / `sdk.py` — reuse `_build_tools()` for initial compile
- `hydra_aci/sdk.py` — reuse `refresh_schemas()` between steps
- `hydra_aci/action_executor.py` — reuse `execute_tool()` for dispatch

**Default policy:** semantic match-best-tool heuristic from `_match_and_execute()`,
promoting existing logic to a named callable so users can replace it.

**Done-signal convention:** `policy()` returns `(None, None)` to signal done, or
raises `StopIteration`. Both must be documented.

**Acceptance criteria:**
- `await sdk.run("Find the price of Product X", "example.com")` runs ≥ 1 step
- Steps appear in the returned trace dict with `{step, tool_name, args, result}` shape
- `max_steps` hard-caps the loop; trace records `done=False` + `reason="max_steps"` if hit
- Passing a custom `policy` callable overrides the default heuristic
- Head 1 API-first routing works within `run()` — if a spec is discovered, `policy` sees
  API-derived tools, not DOM-derived tools

---

## Priority 1 — Sitemap Completion and Links Extraction

### P1-A: Head 1 sitemap XML fetch + parse [IMPLEMENTED]

**Status:** Implemented. Head 1 fetches sitemap URLs from `robots.txt` plus a
`/sitemap.xml` fallback, parses regular `urlset` files and one-level
`sitemapindex` children, bounds the output, and exposes parsed page URLs as
`sitemap_urls`.

**Effort:** S

**Files:** `hydra_aci/heads/head1_scout.py`

**Output:** `ProtocolReport.sitemap_urls: List[str]` populated from parsed XML.
Used by `sdk.crawl()`.

---

### P1-B: Links harvesting in `_with_page` path

**Current gap:** No method collects `<a href>` values from the live page. `export_to_langchain`
returns `innerText` only. `scrape()` needs this for `formats=("links",)`.

**Effort:** S

**Files:** `hydra_aci/action_executor.py` — add `JS_EXTRACT_LINKS` constant and `_extract_links()`
helper alongside the existing `JS_EXTRACT_CONTENT`.

---

## Priority 2 — Knowledge Archive as Open-Source Cache Differentiator

### P2-A: Expose `cache_hit` and `drift_detected` in `scrape()` return value [REMAINS]

**Why:** Firecrawl's `maxAge`/`minAge` is passive TTL. Hydra's drift detection is
structurally different — it invalidates on layout change, not time. Making this
observable in the API output is the evidence for that claim.

**Effort:** S

**Files:** `hydra_aci/sdk.py`, `hydra_aci/heads/head8_archive.py`

---

### P2-B: Execution-trace replay surface [REMAINS]

**Why:** H8 already records traces. A public `sdk.replay(trace_id)` method would close
the gap with browser-use's cloud-only deterministic rerun without requiring a cloud
subscription. This is a genuine open-source differentiator.

**Effort:** M

**Files:** `hydra_aci/sdk.py`, `hydra_aci/heads/head8_archive.py`

---

## Priority 3 — Lightpanda CDP Backend

### P3-A: Working Lightpanda CDP integration in `enclave.py` [REMAINS]

**Current state:** `enclave.py` has a `browser_backend` config field and a log warning;
actual Lightpanda connection is not implemented (falls back to Chromium).

**Why:** Until this is implemented, no runtime-efficiency comparison with Lightpanda
is valid. Lightpanda's Linux-only constraint means this also requires a CI environment
that can run the Lightpanda binary. Windows-native support remains Chromium-only.

**Effort:** M

**Files:** `hydra_aci/enclave.py` — implement the Lightpanda CDP path near lines 148–151;
reuse the existing `cdp_url` wiring pattern used for Browserbase.

**Acceptance criteria:**
- `HydraConfig(browser_backend="lightpanda", cdp_endpoint="ws://localhost:9222")` produces
  a working session without the warning log
- Integration test passes on a Linux CI runner with Lightpanda binary present
- Windows path documents WSL2 requirement; falls back gracefully to Chromium with a clear
  config error, not a silent fallback

---

## Priority 4 — Benchmark Wiring

### P4-A: Benchmark adapters for the new data API methods [REMAINS]

**Why:** `sdk.scrape()`, `sdk.crawl()`, `sdk.extract()`, and `sdk.run()` need adapters
in `benchmarks/harness/adapters/hydra_adapter.py` before any comparative number can be
published.

**Effort:** M

**Files:** `benchmarks/harness/adapters/hydra_adapter.py`,
`benchmarks/harness/tasks/task_definitions.yaml`

**Specific additions:**
- Task 1 (static extraction) → drive via `sdk.scrape()` + `sdk.extract()`
- Task 2 (API discovery) → drive via `sdk.run()` with API-first path
- Task 7 (cache speedup) → drive via `sdk.scrape()` cold then warm; surface `cache_hit` field

---

### P4-B: browser-use and Firecrawl adapters [REMAINS]

**Effort:** M per adapter

**Files:** `benchmarks/harness/adapters/browser_use_adapter.py`,
`benchmarks/harness/adapters/firecrawl_adapter.py`

**Note:** Firecrawl requires an API key; mock-server alternative needed for CI per the
threat-to-validity item in `methodology.md`.

---

## Priority 5 — Documentation and Positioning

### P5-A: README "How Hydra Compares" section [THIS SESSION]

A short factual paragraph + compact capability table in `README.md`, linking
`docs/comparison.md` and the benchmark methodology. No superiority claims.

---

### P5-B: Credential-passing pattern documentation for `sdk.run()` and `sdk.scrape()` [REMAINS]

**Why:** Head 6 (Vault) + Head 7 (HITL) are genuine open-source differentiators vs.
Firecrawl's cloud-profile persistence and browser-use's cloud 1Password integration.
Making the usage pattern visible in docs makes the differentiator actionable.

**Effort:** S

**Files:** `docs/integrations/` — a new `authenticated-sessions.md` guide.

---

## Summary Table

| Item | Category addressed | Effort | Status |
|------|-------------------|--------|--------|
| P0-A `sdk.scrape()` | Firecrawl / data pipeline | S | [IMPLEMENTED] |
| P0-B `sdk.crawl()` | Firecrawl / data pipeline | M | [IMPLEMENTED] |
| P0-C `sdk.extract()` | Firecrawl / data pipeline | S | [IMPLEMENTED] |
| P0-D `sdk.run()` | browser-use / agentic loop | M | [THIS SESSION] |
| P1-A Sitemap XML parse | Firecrawl + crawl() | S | [IMPLEMENTED] |
| P1-B Links harvesting | Firecrawl / scrape() | S | [THIS SESSION / REMAINS] |
| P2-A `cache_hit` / `drift_detected` in API response | Knowledge Archive differentiator | S | [REMAINS] |
| P2-B `sdk.replay()` trace replay | browser-use cloud parity (open source) | M | [REMAINS] |
| P3-A Lightpanda CDP integration | Lightpanda / runtime | M | [REMAINS] |
| P4-A Hydra benchmark adapter wiring | All categories | M | [REMAINS] |
| P4-B browser-use + Firecrawl adapters | All categories | M each | [REMAINS] |
| P5-A README comparison section | Positioning | S | [THIS SESSION] |
| P5-B Authenticated-sessions docs | Vault + HITL positioning | S | [REMAINS] |

---

*Author: Suraj Kuncham · Generated 2026-06-13*
