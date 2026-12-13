# Hydra Benchmark Methodology

> **Status:** Methodology document — no result numbers appear here. Result tables are
> present but marked **[not run]** and will be populated only when real runs are executed
> and their raw log archives are deliberately promoted or linked alongside the report.
> Tables marked **[not run]** MUST NOT be interpreted as
> implying any particular outcome.

> **Current runner state:** `python -m benchmarks.harness.runner --suite local-smoke`
> runs the implemented T1-T5 local reference-app smoke suite. `--suite local-13`
> now selects the 13-task registry and exercises all 13 deterministic scorers in
> dry-run mode. The stdlib refapp now exposes local-13 drift/docs/scrape/extract
> fixtures. Hydra can emit all 13 live rows with 12/12 eligible passes when no
> LLM key is configured, with T4 marked `skipped_no_llm`; Playwright+H5 stealth
> can emit all 13 live rows with 9/9 applicable passes and Hydra-only
> replay/cache/adapter-parity tasks marked `n_a`. In the current local matrix,
> the readiness gate is down to `k < 3` and unavailable `browser_use`; optional
> Crawl4AI/Scrapling/Firecrawl/Lightpanda coverage is still dep/config-gated.
> Public comparison claims require
> `live_readiness.ready_for_category_leader_live_tests: true`.
>
> **First real (non-dry-run) Hydra data point (2026-07-08, `suite_run_id`
> `36f8f7aa-ba0a-4eaa-a514-8fdf07d0e8f9`, `git rev-parse HEAD` = `5e45bb1`):**
> `python -m benchmarks.harness.runner --suite local-13 --adapters hydra --runs 3`
> against the live stdlib refapp — 12 passed, 1 `skipped_no_llm` (T4, no
> `GEMINI_API_KEY`/`OPENAI_API_KEY`/`ANTHROPIC_API_KEY` configured), 0 failed,
> all 3/3 pass@k reruns consistent. AI-usable coverage 12/12 (100%) on eligible
> tasks. **This is Hydra-only** — no baseline (`browser_use`) or runtime/
> extraction competitor has been run yet, so `competitive_evidence` in the
> payload is `true` (a real, non-simulated run happened) but no head-to-head
> comparison exists (`usability_comparison.notes: missing_candidate_or_baseline`).
> Raw evidence was generated locally at
> `benchmarks/results/36f8f7aa-ba0a-4eaa-a514-8fdf07d0e8f9/`. The public
> branch tracks summary pointers by default; per-run packages are promoted or
> externally linked only when publishing a formal benchmark report.
> Note this exercises the **stdlib-refapp local-13 surface**
> (`benchmarks/harness/runner.py` + `benchmarks/refapp/server.py`), not the
> Docker-based Surface-A stack in §2.1 below, which remains unbuilt scaffold —
> the two use different task-id namespaces (`T1`-`T13` here vs.
> `task_01_static_extraction` etc. in §5.2) and are not yet reconciled.
>
> **Finding surfaced by this run, not yet acted on:** T1 (`list_products`,
> described as Hydra's API-first no-browser path) reports `browser_launched:
> true` even though Head 1 discovers a usable `/openapi.json` before any
> browser starts. Root cause, confirmed by reading the code: `HydraSDK.run()`
> (`hydra_aci/sdk.py:2176`, the LLM-agnostic agentic multi-step loop used by this
> task) unconditionally calls `context.select_route("browser_control", ...)`
> and launches the browser enclave (`hydra_aci/sdk.py:2230`, `:2241`, `:2243`)
> **before** any structured-first discovery runs — this is a different code
> path from `mount()`/`compile()`/`probe()`, which do implement structured-first
> routing correctly (verified extensively elsewhere in this repo). This means
> `run()`'s "browser-fallback rate" is effectively 100% regardless of whether a
> structured route exists, which contradicts the "browser is a probe, not a
> driver" project invariant for this specific entry point. Tracked as an open
> question in `docs/plans/tech-debt.md`, not yet fixed — whether `run()` should
> be rerouted through the same structured-first path, or is intentionally a
> separate "always full agentic browser control" primitive, needs an explicit
> decision before changing behavior on a frozen public SDK method name.

---

## 1. Purpose and Principles

This document defines the complete, reproducible procedure for measuring Hydra against
alternative ACI / browser-automation frameworks. It is the credibility-defining companion
to any future benchmark report. A reader with a clone of this repository must be able to
re-run the benchmark from scratch and obtain results from the same distribution.

### 1.1 Core Principles

| Principle | Meaning in practice |
|---|---|
| **Reproducibility** | Pinned dependency versions, deterministic seeds, self-hostable targets, one-command environment setup. |
| **Fairness** | Every system receives the same task strings, the same LLM backend (where the framework permits it), and the same wall-clock timeout. No system is given hints unavailable to others. |
| **Honesty including losses** | Results are published in full, including tasks where Hydra fails or scores worse than a competitor. Selective reporting invalidates the entire exercise. Raw log archives accompany every published table. |
| **ToS safety** | Benchmark targets are self-hosted or stable public read-only pages. No task is designed to defeat bot-protection, solve CAPTCHAs, or otherwise violate a site's Terms of Service. This is a hard design constraint. |
| **Transparency of unknowns** | Anything not yet confirmed is marked `[TODO: confirm]` rather than silently assumed. |

---

## 2. Benchmark Surfaces

Hydra is measured on two complementary surfaces. These are not interchangeable — they
answer different questions.

### 2.1 Surface A — Hermetic LOCAL Reference App (`benchmarks/targets/`)

A Docker Compose stack that runs entirely on `127.0.0.1`. It provides fast, deterministic,
fully controllable targets for **structural metrics**: API-first browser-skip rate, step
reduction, replay cache convergence, token efficiency, and cost-vs-success Pareto curves.
Because the infrastructure is self-hosted, fixture data is seeded from a fixed random seed
(`BENCH_SEED=42`), and layout changes can be injected deterministically.

This is the **primary** surface for Hydra-vs-competitors comparisons. Every published
head-to-head number comes from this surface unless explicitly annotated.

Services (all ports bound to `127.0.0.1` only):

| Service | Port | Role |
|---|---|---|
| `static-site` | 8081 | Nginx-served HTML + Vanilla JS SPA; seeded product catalogue, paginated table, multi-step form |
| `api-service` | 8082 | FastAPI app with `/openapi.json`, JWT-protected CRUD endpoints, seed data from `fixtures/seed.json` |
| `auth-service` | 8083 | Login endpoint issuing JWTs; credentials from `fixtures/users.json` |
| `dashboard` | 8084 | Login-gated SPA that reads from `api-service` |
| `static-site-drift` | 8085 | Drift variant for Task 8; activated via `--profile drift` |

Start command:
```bash
docker compose -f benchmarks/targets/docker-compose.yml up --build -d
# drift variant: docker compose -f benchmarks/targets/docker-compose.yml --profile drift up --build -d
```

### 2.2 Surface B — Published Head-to-Head (WebArena-Verified + WebChoreArena)

For head-to-head comparison against browser-use and Playwright-MCP on **published**
benchmarks that external reviewers can independently verify, we use:

- **WebArena** (self-hosted Docker variant): the canonical multi-step web-agent benchmark
  with a self-hostable server stack. We use the official Docker images pinned to a specific
  release tag. Instructions and Docker Compose files are tracked in
  `benchmarks/webarena/` (to be added).
- **WebChoreArena**: a task suite built on top of WebArena targeting realistic web
  maintenance chores. Uses the same Docker infrastructure.

Both benchmarks are included because:

1. They have **established baselines** for browser-use and Playwright-based agents,
   enabling honest apples-to-apples comparison.
2. The self-hosted Docker infrastructure means the benchmark is **fully reproducible**
   without requiring live third-party sites.
3. Task definitions are fixed by the benchmark authors and **not under Hydra team control**,
   eliminating task-design bias.

#### Why We Avoid Live-Site Benchmarks (WebVoyager / Online-Mind2Web)

We explicitly **do not** use WebVoyager or the Online variant of Mind2Web for published
head-to-head results because:

- Live websites change without notice, making longitudinal comparisons invalid.
- Automated agent traffic to live sites can violate Terms of Service and/or break rate
  limits, creating legal and ethical risk.
- Results are non-reproducible by external parties who cannot snapshot the live pages at
  the exact moment of the original run.

These benchmarks may be used informally for internal development feedback, but their
results will never appear in published comparison tables.

---

## 3. Fixed-LLM-Backend Rule

**All systems that accept an external LLM configuration are driven with the same model
and settings.** This is a hard requirement, not a preference.

| Parameter | Value |
|---|---|
| **Model ID** | `claude-sonnet-4-5` (or the most recent Sonnet-class model — pinned at run time; recorded in `snapshots/llm-config.txt`) |
| **Temperature** | `0` (deterministic sampling) |
| **Task prompt** | Verbatim string from `benchmarks/tasks/tasks.yaml`; identical bytes passed to every adapter |
| **System prompt** | None added by the harness; adapters may use their own internal system prompt, which is logged and disclosed |
| **API key** | Same key for all systems calling the same provider; passed via environment variable, never written to logs |

Deviations (forced by a framework that does not support the shared model) are documented
per system and per result row with an asterisk. Results marked with an asterisk cannot be
directly compared on cost or latency grounds.

The model ID and temperature are recorded in `benchmarks/results/<run-id>/llm-config.txt`
at the start of every run. A run where this file is absent or differs from the above table
is considered invalid for published comparison.

---

## 4. Systems Under Test

### 4.1 Hydra (subject system)

Hydra compiles any website into typed, callable tools for any LLM. Differentiating
claims to be *validated* (not asserted) by this benchmark:

- API-first discovery before DOM traversal — does it reduce steps and browser interactions?
- Persistent fingerprint cache with drift detection — does the warm run measurably accelerate
  repeat tasks?
- Execution-trace replay — does replaying a prior trace succeed without re-discovery?
- Framework-agnostic LLM adapters — do results replicate across OpenAI-compatible,
  Anthropic, and a third adapter?

Version pinning: `git rev-parse HEAD` is recorded per run. `pip freeze` output is written
to `benchmarks/harness/snapshots/hydra-deps.txt` at run start.

### 4.2 Competitors

Each system under test is wrapped in an adapter class in
`benchmarks/harness/adapters.py` (`HydraAdapter`, `BrowserUseAdapter`,
`PlaywrightAdapter`, `PlaywrightStealthAdapter`, `Crawl4AIAdapter`,
`ScraplingAdapter`, `FirecrawlAdapter`, `LightpandaAdapter`), sharing the
`run_task(task_spec, base_url) -> TaskMetrics` interface. If a system does not support a
task category by design (e.g. replay for browser-use), the cell is marked **N/A** rather
than scored as a failure. Additional competitor adapters plug in via the same interface.

| System | Description | Version pinning | Adapter status |
|---|---|---|---|
| **browser-use** | LLM-driven browser agent using Playwright with a vision + DOM hybrid approach | `pip freeze` snapshot; pin `browser-use==<version>` in `requirements-bench.txt`; record whether `BROWSER_USE_API_KEY` or a direct model-provider key is used | Runnable-shaped; dep-guarded; beta/legacy Agent import compatible |
| **Playwright** | Raw local Playwright browser automation baseline without API discovery, LLM planning, or H5 camouflage | `pip freeze` snapshot plus installed Chromium revision | Runnable local adapter; covers local-13 applicable browser/extraction/crawl rows |
| **Playwright + H5 stealth** | Local Playwright baseline with Hydra H5 fingerprint scripts and biometric navigation/input/click primitives | `pip freeze`; installed Chromium revision; optional `BENCH_STEALTH_SEED` | Runnable local adapter; inherits Playwright local-13 applicable task coverage |
| **Crawl4AI** | Open-source web crawler/scraper focused on LLM-ready markdown and crawl outputs | `pip freeze`; `crawl4ai` package version | Runnable-shaped; dep-guarded; covers local-13 applicable drift/docs/scrape/extract/crawl rows |
| **Scrapling** | Open-source adaptive scraping/fetching library with Fetcher and StealthyFetcher modes | `pip freeze`; `scrapling` package version; `SCRAPLING_FETCHER` mode | Runnable-shaped; dep-guarded; covers local-13 applicable fetch/extract/crawl rows |
| **Firecrawl** | Managed web-scraping and crawling API with `/v1/scrape`, `/v1/extract`, `/v1/crawl` primitives | `FIRECRAWL_API_URL` plus cloud API response headers where available; no SDK import required for the local adapter | Runnable-shaped; dep-guarded; covers local-13 applicable scrape/extract/crawl rows |
| **Lightpanda** | Lightweight headless browser with CDP interface and MCP tool surface | Binary version string from `lightpanda --version`; CDP endpoint pinned via `LIGHTPANDA_CDP_URL` | Runnable-shaped; dep-guarded; uses Hydra's Lightpanda CDP backend with API-first disabled and covers local-13 applicable browser/extraction/crawl rows |
| **Skyvern** | Cloud-native browser automation using computer vision and LLMs | Docker image digest `sha256:...` `[TODO: confirm latest stable tag]` | Stub — not wired |
| **LaVague** | Natural-language to Selenium/Playwright actions via local or remote LLM | `pip freeze`; `lavague==<version>` `[TODO: confirm PyPI name]` | Stub — not wired |
| **AgentQL** | Semantic web-query SDK that resolves elements via a cloud API | SDK version from `pip freeze`; cloud API version external `[TODO: confirm versioning policy]` | Stub — not wired |
| **Stagehand (Browserbase)** | Browserbase-hosted browser automation SDK with act/extract/observe primitives | npm/pip package lock; Browserbase environment version `[TODO: confirm]` | Stub — not wired |

> **Cloud-backed system caveat:** Firecrawl, Skyvern, AgentQL, and Stagehand rely on
> external cloud APIs whose internals may change without notice. Published results for
> these systems carry a "cloud-API version uncontrolled" footnote and cannot be trivially
> reproduced by a third party without valid API credentials.

---

## 5. Task Suite

### 5.1 Design Rationale

All tasks run against the hermetic LOCAL surface (Section 2.1) unless explicitly noted.
Task definitions are frozen in `benchmarks/tasks/tasks.yaml` before any Hydra run is
executed; the fixture hash (`sha256sum benchmarks/tasks/tasks.yaml`) is recorded at the
start of each run to prove the task set was not modified post-hoc.

Difficulty tiers: **T1 Trivial**, **T2 Moderate**, **T3 Complex**, **T4 Adversarial**.

### 5.2 Task Definitions

13 tasks are defined. Tasks with `hydra_only: true` are marked **H-only** and listed as
N/A for all other systems.

| Task ID | Title | Tier | H-only | Target service | Evaluator |
|---|---|---|---|---|---|
| `task_01_static_extraction` | Static Structured Data Extraction | T1 | No | `static-site` | `exact_match` |
| `task_02_api_discovery` | API Discovery and Tool Compilation | T2 | No | `api-service` | `http_status` |
| `task_03_multistep_form` | Multi-Step Form Submission | T2 | No | `static-site` | `exact_match` |
| `task_04_authenticated_dashboard` | Authenticated Dashboard Access | T3 | No | `auth-service` + `dashboard` | `exact_match` |
| `task_05_spa_lazy_load` | SPA Navigation and Lazy-Loaded Content | T2 | No | `static-site` | `exact_match` |
| `task_06_trace_replay` | Execution-Trace Replay | T2 | **Yes** | `api-service` | `exact_match` |
| `task_07_cache_warmup` | Cache Warm-Up and Repeat-Visit Speedup | T1/T3 | No | `static-site` | `exact_match` |
| `task_08_layout_drift` | Robustness to Layout Drift | T4 | No | `static-site-drift` | `exact_match` |
| `task_09_docs_extraction` | Documentation Page Structured Extraction | T2 | No | `static-site` | `fuzzy_match` |
| `task_10_adapter_parity` | Cross-Framework Tool Invocation (Adapter Parity) | T3 | **Yes** | `api-service` | `exact_match` |
| `task_11_scrape` | Single-Page Scrape to Markdown | T1 | No | `static-site` | `fuzzy_match` |
| `task_12_extract` | Structured Extraction via JSON Schema | T2 | No | `static-site` | `exact_match` |
| `task_13_crawl` | Multi-Page BFS Crawl | T2 | No | `static-site` | `fuzzy_match` |

Canonical prompt strings and ground-truth references are in `benchmarks/tasks/tasks.yaml`.
The harness passes the prompt verbatim to every adapter with no modification.

---

## 6. Metrics

All metrics are defined precisely below. Metrics marked **Hydra-only** apply exclusively
to Hydra runs; cross-tool comparisons use only the shared metrics.

### 6.1 Task Success Rate (shared)

| Metric | Definition |
|---|---|
| **pass@1** | Fraction of k independent attempts where the very first attempt succeeds. Range [0, 1]. |
| **pass@3** | Fraction of k-attempt windows where at least one of the first three attempts succeeds. Reported for k >= 3. |
| **Measurement** | Automated evaluator compares `result.output` against `task.ground_truth` using the task's evaluator (exact\_match, fuzzy\_match, or http\_status). |
| **k (run count)** | k >= 3 per (system, task) pair. Default k = 5. Published results state k explicitly. |

Both pass@1 and pass@3 are reported. pass@1 reflects real-world first-try reliability.
pass@3 reflects the probability that a practitioner succeeds within three retries, which
is more relevant for agentic workflows where retry is cheap.

### 6.2 Steps to Complete (shared)

| Metric | Definition |
|---|---|
| **Definition** | Number of discrete agent actions (tool calls, browser interactions, HTTP requests) issued before reaching a terminal state. |
| **Unit** | Integer count per attempt |
| **Measurement** | Counted from `result.action_log`; the harness counts `len(action_log)`. |
| **Cross-tool fairness note** | Step granularity differs between systems. If a system batches multiple interactions into one opaque call, that counts as 1 step. This is documented per system. |

### 6.3 Wall-Clock Latency (shared)

| Metric | Definition |
|---|---|
| **Definition** | Elapsed wall-clock time from task dispatch to terminal state. |
| **Unit** | Seconds |
| **Measurement** | `time.perf_counter()` recorded by the harness before and after `asyncio.wait_for(adapter.run(task), timeout=120)`. Adapters do not self-time. |
| **Timeout** | 120 s per attempt. Timed-out attempts are recorded with `status="timeout"` and `latency_s=120`. |
| **Reported statistics** | Median and IQR across k attempts. High-variance cells (IQR / median > 0.5) are flagged. |

### 6.4 Token Counts and Dollar Cost (shared)

| Metric | Definition |
|---|---|
| **input\_tokens** | Total LLM input tokens consumed by all LLM calls within a single attempt. |
| **output\_tokens** | Total LLM output tokens consumed. Reported separately from input. |
| **Measurement** | Intercepted at the LLM client layer. Adapters must not suppress usage metadata. Systems that do not expose usage data record 0 and are marked with an asterisk. |
| **Dollar cost** | Computed post-hoc from `(input_tokens * price_per_input_token) + (output_tokens * price_per_output_token)` using the provider's published pricing at the date of the run. Informational only — pricing changes over time. |

### 6.5 API-First Browser-Skip Rate (Hydra-only)

| Metric | Definition |
|---|---|
| **Definition** | Fraction of task steps satisfied directly via API calls (no DOM/browser interaction required). Value in [0, 1]. |
| **Interpretation** | A high rate confirms Hydra's API-first differentiator is activating. A rate near 0 means the task forced DOM fallback. |
| **Measurement** | Counted from `result.action_log`: steps with `action_type == "api_call"` divided by total steps. |
| **Step reduction delta** | Reported as the difference in median steps between Hydra (with API-first) and browser-use (DOM-only) on the same task, where both succeed. Positive = Hydra took fewer steps. |

### 6.6 Replay Cache-Hit-Rate Convergence (Hydra-only)

| Metric | Definition |
|---|---|
| **Definition** | For Task 6 (trace replay): whether the replay attempt succeeds without re-issuing discovery requests, verified by confirming `result.hydra_metadata.cache_hit == true` and `action_log` contains zero discovery actions. |
| **Speedup ratio** | For Task 7 (cache warmup): `latency_cold / latency_warm`. Both attempts must succeed. A ratio > 1.0 is a speedup. Competitors without a cache show ratio ≈ 1.0, which is the honest result. |
| **Cache-hit rate** | Across all warm-run attempts of a target: fraction where `hydra_metadata.cache_hit == true`. |

### 6.7 Token Efficiency (Hydra-only)

| Metric | Definition |
|---|---|
| **Definition** | `(input_tokens + output_tokens) / steps` — tokens consumed per discrete agent action. Lower is more efficient. |
| **Reported as** | Median tokens-per-step across successful attempts, compared between Hydra and the relevant competitor on identical tasks. |

### 6.8 Cost-vs-Success Pareto (Hydra-only, cross-system comparison)

For each task, plot dollar cost (Section 6.4) on the x-axis against pass@1 on the y-axis
for all systems that completed the task. A system on the Pareto frontier achieves a given
success rate at lower cost, or a higher success rate at the same cost.

This chart is generated by `benchmarks/harness/report.py` from `results.json`. It will be
populated only after real runs are executed.

### 6.9 Robustness-to-Drift Score (shared, Task 8 only)

| Metric | Definition |
|---|---|
| **Definition** | `pass@1(drifted target) / pass@1(original target)` for the same logical task. Range [0, 1]. |
| **Score of 1.0** | Drift had no effect on success rate. |
| **Score < 1.0** | Some attempts that succeeded on the original target failed after the controlled layout change. |

### 6.10 AI-Usable Web Coverage and Hydra Lift (suite-level)

This is the headline metric family for the project vision, but it is computed
only from benchmark rows in the current run payload.

### 6.11 Authenticated Structured Execution Rate (Hydra-only)

| Metric | Definition |
|---|---|
| **Auth/session reuse rate** | Fraction of eligible scrape/crawl/extract operations that executed with `authenticated=True` and recorded redaction-safe H6 signer metadata. |
| **Credential exposure failures** | Count of attempts where a cookie, bearer token, API key, or canary secret appears in result payloads, traces, archive records, or benchmark notes. Any non-zero value blocks publishing the run. |
| **Measurement** | Counted from Hydra metadata and redaction-audit checks. The benchmark report may cite this only from real run artifacts, never from dry-run configuration. |

### 6.12 Verifier Coverage (Hydra-only)

| Metric | Definition |
|---|---|
| **Verifier coverage** | Diagnostic from `TraceVerifier.coverage()` showing which deterministic replay evidence classes are covered. |
| **Measurement** | Published in Hydra run summaries as redaction-safe metadata: covered heads, covered sources, covered operations, uncovered operation classes, and whether the S7-G target ratio is met. This is not a live-web success score; it is a proof-surface readiness signal for replayable capabilities. |

### 6.13 Redaction Audit (Hydra-only)

| Metric | Definition |
|---|---|
| **Canary leak count** | Number of exact canary-secret matches found by `python -m hydra_aci.audit.redaction` across logs, traces, capability catalogs, benchmark artifacts, and the H8 SQLite archive. |
| **Measurement** | CI should run the audit with `--canary` and `--archive-db` after producing artifacts. Exit code `0` is clean; exit code `1` blocks publication. Audit reports include canary SHA-256 and locations only, never the raw canary. |

| Metric | Definition |
|---|---|
| **Eligible tasks** | Tasks with a real attempted outcome. Rows marked `skipped_*`, `not_available`, or `n_a` are excluded from the denominator. |
| **AI-usable coverage** | `passed / eligible_tasks`. A task is AI-usable when the adapter completes it and the deterministic scorer passes. |
| **No-browser usable coverage** | `passed_without_browser / eligible_tasks`. For Hydra, this captures tasks completed via API/MCP/static structured data/replay paths without launching a browser. |
| **Browser-required success coverage** | `passed_with_browser / eligible_tasks`. This captures success that still needed live browser execution. |
| **Hydra lift vs baseline** | Difference between Hydra and the configured baseline adapter's AI-usable coverage, reported in percentage points and as relative lift. |

Dry runs and missing-baseline runs emit this block with
`competitive_evidence: false`. Published claims such as "Hydra makes X% of this
benchmark surface AI-usable" require a live run, raw logs, and the exact task
suite denominator to be cited. The metric must not be generalized to the whole
web until the suite is expanded to a representative corpus.

---

## 7. Harness Design

### 7.1 Directory Layout

```
benchmarks/
  refapp/
    server.py                  # Hermetic local reference app (stdlib http.server)
  harness/
    runner.py                  # Suite entry point; k-run loop (pass@1 / pass@k); results writer
    adapters.py                # Hydra, browser-use, Playwright, Crawl4AI, Scrapling, Firecrawl, Lightpanda adapters
    tasks.py                   # local-smoke + local-13 TaskSpec suites and deterministic scorers
    metrics.py                 # TaskMetrics / RunSummary / WallTimer
  webarena/
    run_webarena.py            # WebArena-Verified + WebChoreArena head-to-head scaffold (Docker)
    docker-compose.yml         # Pinned WebArena site containers
  targets/
    docker-compose.yml         # [scaffold] reference-app stack for Surface-B parity
  results/
    .gitkeep                   # Results files (latest.json, REPORT.md) written here
  results.schema.json          # JSON Schema for result records (Section 7.4)
```

> Note: the local Surface-A harness ships eight adapters today (`hydra`,
> `browser_use`, `playwright`, `playwright_stealth`, `crawl4ai`, `scrapling`,
> `firecrawl`, `lightpanda`). Earlier drafts of this doc described
> a per-system `adapters/` sub-package and an `evaluators/` tree; those were
> consolidated into `adapters.py` + `tasks.py` (scorers).

### 7.2 Adapter Contract

The current local suites use the lightweight `run_task` contract:

```python
class ExampleAdapter:
    name: str

    async def run_task(self, task_spec: TaskSpec, base_url: str) -> TaskMetrics:
        ...
```

The legacy YAML runner keeps a `SystemAdapter` base for older task files:

```python
class SystemAdapter(ABC):
    system_name: str   # e.g. "hydra", "browser_use"
    version: str       # pinned version string, recorded at init

    async def run(self, task: Task) -> Result:
        """
        Execute the task and return a Result.

        Requirements (from this methodology):
        - Attempt the task described by task.resolve_prompt().
        - Return a Result with status in {"success","failure","timeout","error"}.
        - Populate result.action_log with one entry per discrete agent action.
        - Never write credentials (API keys, passwords from the task prompt) to stdout.
        - Must not suppress exceptions silently.
        - Must not read from a cache shared with another system.
        """
```

`Task` and `Result` are dataclasses in `benchmarks/harness/runner.py`. Their JSON
serialisation is the result record schema (Section 7.4).

### 7.3 Execution Environment

| Setting | Value |
|---|---|
| **Container** | All runs execute inside Docker using `benchmarks/Dockerfile.bench` (Python 3.11, Playwright, all adapter dependencies pinned) |
| **Isolation** | Each run gets a fresh container; no state persists between tasks except Hydra's cache (which is explicitly managed per Section 6.6) |
| **LLM credentials** | Passed via environment variables (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, etc.); never written to logs or results files |
| **Seed control** | `BENCH_SEED=42` for all runs; reference app fixture data is generated deterministically from this seed |
| **Run count k** | Default k = 5 independent attempts per (system, task) pair |
| **Network** | Container network blocks external traffic except to whitelisted endpoints (local reference app services and, where required, cloud APIs — noted per system) |
| **Timeout** | 120 s per attempt; enforced by `asyncio.wait_for()` in the harness, not by the adapter |

### 7.4 Result Record Schema

The current local suite writes `benchmarks/results/latest.json` and
`benchmarks/results/REPORT.md` as public summary pointers, plus a run-specific
local evidence package at `benchmarks/results/<suite_run_id>/`. Per-run
packages are ignored by default unless deliberately promoted for a release or
published benchmark report. The package contains:

| File | Purpose |
|---|---|
| `summary.json` | Redaction-safe copy of the combined payload for this invocation |
| `attempts.jsonl` | One redaction-safe JSON object per adapter/task attempt before pass@k summarisation |
| `environment.json` | Python/platform, adapter list, run settings, and selected env-var SET/UNSET state |
| `llm-config.txt` | Model/temperature plus LLM key presence, never key values |
| `pip-freeze.txt` | Dependency snapshot from `python -m pip freeze` |

Dry-run evidence packages are useful for verifier/import checks but remain
`competitive_evidence: false`.

The legacy YAML runner writes one JSON object per attempt to
`results/<run-id>/results.json`. The authoritative schema is
`benchmarks/results.schema.json`. Key fields:

| Field | Type | Description |
|---|---|---|
| `run_id` | string | UUID shared by all records in one harness invocation |
| `timestamp_iso` | string | UTC start time of this attempt (ISO 8601) |
| `system` | enum | One of: hydra, browser\_use, playwright, playwright\_stealth, crawl4ai, scrapling, firecrawl, lightpanda, skyvern, lavague, agentql, stagehand |
| `system_version` | string | Pinned version string or git SHA |
| `task_id` | string | e.g. `task_01_static_extraction` |
| `attempt` | integer | 1-indexed attempt within the k-run set |
| `status` | enum | success / failure / timeout / error |
| `latency_s` | number | Harness-measured wall-clock seconds (120 if timeout) |
| `steps` | integer | Discrete agent actions taken |
| `input_tokens` | integer | LLM input tokens consumed |
| `output_tokens` | integer | LLM output tokens consumed |
| `evaluator_pass` | boolean | Automated evaluator verdict |
| `action_log` | array | Per-step action records |
| `hydra_metadata` | object\|null | Hydra-only: `compile_time_s`, `cache_hit`, `cache_miss_reason`, `drift_detected`, `tools_compiled` |

### 7.5 Reproduce in Three Commands

```bash
# 1. Clone the repository
git clone https://github.com/Suraj1235/Hydra-aci && cd Hydra-aci

# 2. Start the self-hosted target stack
docker compose -f benchmarks/targets/docker-compose.yml up --build -d

# 3. Run the full benchmark (k=5)
docker run --rm \
  --network bench-net \
  -e ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY" \
  -e BENCH_SEED=42 \
  hydra-bench:latest \
  python benchmarks/harness/runner.py \
    --all-systems --all-tasks --runs 5 \
    --output benchmarks/results/
```

Raw logs and `results.json` are written locally to `benchmarks/results/<run-id>/`.
Inspect with:

```bash
python -c "
import json, pathlib, sys
runs = sorted(pathlib.Path('benchmarks/results').iterdir())
if not runs: sys.exit('No results found.')
data = json.loads((runs[-1] / 'results.json').read_text())
print(json.dumps(data[:3], indent=2))
print(f'... ({len(data)} total records)')
"
```

---

## 8. Statistical Validity

### 8.1 Minimum Run Count

The minimum accepted k is **3** independent attempts per (system, task) pair. Published
results use k = 5. Any table entry based on k < 3 is marked `[insufficient k]` and
excluded from Pareto charts and aggregate comparisons.

### 8.2 Reported Statistics

From k attempts per (system, task) cell:

- **pass@1**: fraction of k attempts where `evaluator_pass == true` on the first attempt
  (i.e., `attempt == 1`). Formally: `sum(evaluator_pass for attempt==1) / num_first_attempts`.
  Since k is the run count, this equals the fraction of runs that passed.
- **pass@3 / pass@k**: whether at least one of the first 3 attempts, or first k attempts,
  in the k-run set passed. A run where only the second attempt succeeds has `pass@1=0`
  and `pass@k=1`; `pass@k` is never an "all attempts passed" metric.
- **Median latency (seconds)**: median of `latency_s` across k successful or failed
  attempts. Timeout attempts (latency_s = 120) are included.
- **IQR latency (seconds)**: inter-quartile range.
- **High-variance flag**: applied when IQR / median > 0.5.
- **Median steps**: median of `steps` across k attempts.
- **Median input + output tokens**: medians reported separately.
- **Median dollar cost**: derived from token medians and provider pricing at run date.

### 8.3 Exclusion Policy

- `status == "error"` records (harness-level crash, distinct from task failure) are
  excluded from statistical aggregation and logged separately in `error_log.txt`.
- A (system, task) cell where more than 50% of attempts are `status == "error"` is marked
  `[harness error — see logs]` and excluded from comparisons.

---

## 9. Fairness and Threats to Validity

### 9.1 Model Parity

All systems that accept an external LLM configuration use the same model and temperature
(Section 3). Systems with a hard-coded or proprietary internal model (e.g., cloud-hosted
Skyvern) cannot achieve full model parity. Their result rows carry the footnote:
"model parity not achievable — internal model used". This is not grounds for exclusion;
it reflects real-world usage and is disclosed, not hidden.

### 9.2 Prompt Parity

Each task has one canonical prompt string in `tasks/tasks.yaml`. The same string is
passed verbatim to every adapter. No system receives additional hints, few-shot examples,
or chain-of-thought scaffolding that is not available to all others. Adapter-internal
system prompts are logged in `<system>_<task>_<attempt>.log`.

### 9.3 Cache Fairness

- **Tasks 1–5, 8–13 (correctness tasks):** Hydra's cache directory is cleared between
  independent attempts (`rm -rf .hydra_cache/`). No system benefits from a prior run.
- **Task 6 (trace replay) and Task 7 (cache warmup):** The warm-run cache state is
  produced by the immediately preceding cold run in the same session. This is controlled
  and documented. Competitors' latencies on a second run are also recorded and labelled
  "repeat run, no cache mechanism".

### 9.4 Acknowledged Threats

| Threat | Impact | Mitigation |
|---|---|---|
| Self-hosted target is simpler than production web apps | Scores may not generalise to complex real-world sites | Surface B (WebArena) provides harder, externally designed tasks |
| Cloud-API systems may change between runs without a version bump | Longitudinal comparisons are invalid for those systems | Record API version where queryable; mark cells "cloud-API version uncontrolled" |
| Token counting via proxy may miss system-internal LLM calls | Under-counting for opaque systems | Note per system; prefer adapters that expose usage metadata |
| k = 5 runs is low for rare failure modes | Variance estimates noisy for low-pass-rate tasks | Flag all cells with pass@1 < 0.4 as "insufficient data — pending more runs" |
| Benchmark author (Hydra team) designed tasks 1–13 | Risk of unconscious target leakage into Hydra's implementation | Task definitions frozen before Hydra is run; fixture hash committed before first run |
| Cloud-API competitors require paid keys | Reproducibility requires valid accounts | Mock-server alternatives planned for CI use `[TODO: implement]` |
| ToS-safe constraint excludes tasks requiring third-party auth | May understate real-world capability gaps | Acknowledged as an explicit design trade-off; use WebArena tasks for broader coverage |
| Surface B (WebArena) task set was not designed by Hydra team | May include tasks Hydra cannot currently handle | This is intentional — it controls for selection bias |

---

## 10. Result Tables (to be populated)

The tables below define the schema of published results. All cells are currently marked
**[not run]**. A cell changes to a numeric value only when a raw log entry in
`results/<run-id>/results.json` exists for that (system, task) pair and has been reviewed
for correctness.

**Policy:** No number appears in a published result table without a corresponding raw
`results.json` record. Partial runs (some systems tested, others not yet) are permitted
provided untested cells are marked `[not run]` rather than omitted.

### 10.1 Task Success Rate (pass@1 / pass@3)

> These values will be populated by `benchmarks/harness/runner.py` runs against the LOCAL
> reference app (`benchmarks/targets/`).

| Task | Tier | Hydra | browser-use | Firecrawl | Lightpanda | Skyvern | LaVague | AgentQL | Stagehand |
|---|---|---|---|---|---|---|---|---|---|
| task\_01\_static\_extraction | T1 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_02\_api\_discovery | T2 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_03\_multistep\_form | T2 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_04\_authenticated\_dashboard | T3 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_05\_spa\_lazy\_load | T2 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_06\_trace\_replay | T2 | [not run] | N/A | N/A | N/A | N/A | N/A | N/A | N/A |
| task\_07\_cache\_warmup | T1/T3 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_08\_layout\_drift | T4 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_09\_docs\_extraction | T2 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_10\_adapter\_parity | T3 | [not run] | N/A | N/A | N/A | N/A | N/A | N/A | N/A |
| task\_11\_scrape | T1 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_12\_extract | T2 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_13\_crawl | T2 | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |

Format: `pass@1 / pass@3` (e.g., `0.80 / 1.00`). N/A = task not applicable to system by design.

### 10.2 Median Latency (seconds) and Median Steps

> To be populated by `benchmarks/harness/runner.py` runs.

| Task | Hydra (s / steps) | browser-use (s / steps) | Firecrawl (s / steps) | Lightpanda (s / steps) |
|---|---|---|---|---|
| task\_01\_static\_extraction | [not run] | [not run] | [not run] | [not run] |
| task\_02\_api\_discovery | [not run] | [not run] | [not run] | [not run] |
| task\_03\_multistep\_form | [not run] | [not run] | [not run] | [not run] |
| task\_04\_authenticated\_dashboard | [not run] | [not run] | [not run] | [not run] |
| task\_05\_spa\_lazy\_load | [not run] | [not run] | [not run] | [not run] |
| task\_11\_scrape | [not run] | [not run] | [not run] | [not run] |
| task\_12\_extract | [not run] | [not run] | [not run] | [not run] |
| task\_13\_crawl | [not run] | [not run] | [not run] | [not run] |

### 10.3 Token Counts and Dollar Cost (per attempt, median)

> To be populated by `benchmarks/harness/runner.py` runs.

| Task | Hydra (in / out / $) | browser-use (in / out / $) | Firecrawl (in / out / $) | Lightpanda (in / out / $) |
|---|---|---|---|---|
| task\_01\_static\_extraction | [not run] | [not run] | [not run] | [not run] |
| task\_02\_api\_discovery | [not run] | [not run] | [not run] | [not run] |
| task\_03\_multistep\_form | [not run] | [not run] | [not run] | [not run] |
| task\_04\_authenticated\_dashboard | [not run] | [not run] | [not run] | [not run] |
| task\_11\_scrape | [not run] | [not run] | [not run] | [not run] |
| task\_12\_extract | [not run] | [not run] | [not run] | [not run] |
| task\_13\_crawl | [not run] | [not run] | [not run] | [not run] |

Dollar cost is informational. Pricing basis will be recorded alongside run metadata.

### 10.4 Hydra-Specific Structural Metrics

> To be populated by `benchmarks/harness/runner.py` runs (Hydra adapter only).

| Task | API-first skip rate | Step delta vs browser-use | Cache hit rate | Auth/session reuse rate | Speedup ratio (cold/warm) | Median compile time (s) |
|---|---|---|---|---|---|---|
| task\_01\_static\_extraction | [not run] | [not run] | [not run] | N/A | [not run] | [not run] |
| task\_02\_api\_discovery | [not run] | [not run] | [not run] | N/A | [not run] | [not run] |
| task\_04\_authenticated\_dashboard | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_06\_trace\_replay | N/A | N/A | [not run] | N/A | N/A | N/A |
| task\_07\_cache\_warmup | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_08\_layout\_drift | [not run] | [not run] | [not run] | N/A | [not run] | [not run] |
| task\_11\_scrape | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |
| task\_13\_crawl | [not run] | [not run] | [not run] | [not run] | [not run] | [not run] |

### 10.5 WebArena / WebChoreArena Head-to-Head

> To be populated by `benchmarks/webarena/` runs (not yet implemented).

| Benchmark | Metric | Hydra | browser-use | Playwright-MCP | Notes |
|---|---|---|---|---|---|
| WebArena (self-hosted) | pass@1 (all tasks) | [not run] | [not run] | [not run] | Docker run ID to be recorded |
| WebArena (self-hosted) | Median steps | [not run] | [not run] | [not run] | |
| WebChoreArena | pass@1 (all tasks) | [not run] | [not run] | [not run] | Docker run ID to be recorded |
| WebChoreArena | Median steps | [not run] | [not run] | [not run] | |

---

## 11. Reporting Policy

Results are cross-referenced to **[`gtm/benchmark-report.md`](../../gtm/benchmark-report.md)**,
which is the consumer-facing summary. The policy governing both files:

1. **No number without a log.** A numeric value appears in a result table only when a
   corresponding record exists in a cited evidence package
   (`results/<suite_run_id>/attempts.jsonl`) or legacy
   `results/<run-id>/results.json`, and the run id is cited in the table footnote.
2. **Partial runs are allowed, but must be labelled.** If only Hydra and browser-use have
   been run, the other system cells stay `[not run]`, not blank.
3. **Re-runs preserve history.** If a cell is updated (e.g., after fixing a bug), the
   prior result is kept visible (struck through or in an archive subsection) with the
   reason for re-running stated. Prior results are never silently deleted.
4. **run\_id provenance.** Each published table identifies the `suite_run_id` or
   legacy `run_id` UUID and the `git rev-parse HEAD` of this repository at run time.
5. **Lockfiles and traces released alongside results.** The evidence package's
   `pip-freeze.txt`, `llm-config.txt`, `environment.json`, and, where feasible,
   anonymised action traces are committed alongside or linked from the report.
6. **Dry runs are non-competitive.** Harness dry-run output is labelled at the payload,
   run, and Markdown-report levels, including `competitive_evidence: false` in JSON.
   It may verify scorers/imports, but it cannot populate a competitive result table or
   support a public capability claim.

---

*This methodology document contains no performance results. All differentiating claims
listed in Section 4.1 are hypotheses to be tested against the evidence collected by this
harness, not conclusions.*
