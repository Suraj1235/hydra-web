# Hydra Benchmark Suite

This directory contains the benchmark harness that measures Hydra against
alternative ACI / browser-automation frameworks.

## Related documents

- **Methodology**: [docs/benchmarks/methodology.md](../docs/benchmarks/methodology.md)
  — task definitions, metrics, fairness principles, and the result-record schema.
- **Benchmark report**: [gtm/benchmark-report.md](../gtm/benchmark-report.md)
  — result tables (intentionally empty until real runs are published).

---

## Directory structure

```
benchmarks/
  harness/
    runner.py                  # Entry point; local-smoke runner, readiness gate, legacy YAML runner
    adapters.py                # Hydra, browser-use, Playwright, Crawl4AI, Scrapling, Firecrawl, Lightpanda adapters
    tasks.py                   # local-smoke + local-13 TaskSpec definitions and scorers
    fixtures/                  # Ground-truth fixtures and snapshots
    snapshots/                 # pip freeze outputs captured at run time
  tasks/
    tasks.yaml                 # Canonical task definitions — 13 tasks (10 original + 3 new)
  targets/
    docker-compose.yml         # Self-hosted target app stack
    static-site/               # [TODO] Nginx + SPA source
    api-service/               # [TODO] FastAPI source
    auth-service/              # [TODO] Auth service source
    dashboard/                 # [TODO] Dashboard SPA source
  results/
    .gitkeep                   # Results are git-ignored; directory kept for tooling
  results.schema.json          # JSON Schema for result records (methodology §5.4)
  README.md                    # This file
```

---

## Reproduce in 3 commands

These are the canonical commands from [methodology §5.5](../docs/benchmarks/methodology.md#55-reproduce-in-3-commands).

```bash
# 1. Clone the repository
git clone https://github.com/Suraj1235/Hydra-aci && cd Hydra-aci

# 2. Start the self-hosted target stack and benchmark container
docker compose -f benchmarks/targets/docker-compose.yml \
               -f benchmarks/Dockerfile.bench up --build -d

# 3. Run the full benchmark
docker run --rm \
  --network bench-net \
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  -e BENCH_SEED=42 \
  hydra-bench:latest \
  python benchmarks/harness/runner.py --all-systems --all-tasks --runs 5 \
  --output benchmarks/results/
```

Raw logs and `results.json` are written locally to `benchmarks/results/<run-id>/`.
Per-run result folders are ignored by default unless deliberately promoted for a
release or published benchmark report.

---

## Running locally (development)

### Prerequisites

- Python 3.11+
- Docker + Docker Compose (for the target stack)
- `pip install -e .[dev]` from the repo root
- `pip install pyyaml` (harness dependency)

### Start the target stack

```bash
docker compose -f benchmarks/targets/docker-compose.yml up --build -d
```

Set the target URL environment variables (adjust ports if needed):

```bash
export BENCH_STATIC_SITE_URL=http://127.0.0.1:8081
export BENCH_API_SERVICE_URL=http://127.0.0.1:8082
export BENCH_AUTH_SERVICE_URL=http://127.0.0.1:8083
export BENCH_DASHBOARD_URL=http://127.0.0.1:8084
export BENCH_DOCS_SNAPSHOT_URL=http://127.0.0.1:8081
export BENCH_SEED=42
```

For Firecrawl, also set one of:

```bash
export FIRECRAWL_API_KEY="fc-..."            # cloud default: https://api.firecrawl.dev
export FIRECRAWL_API_URL="http://..."        # self-hosted endpoint; may omit the key
```

For Lightpanda, start the binary (Linux/WSL2 only) then set:

```bash
# Option A: self-hosted binary
lightpanda serve --host 127.0.0.1 --port 9222 &
export LIGHTPANDA_CDP_URL=ws://127.0.0.1:9222

# Option B: cloud endpoint
export LIGHTPANDA_CDP_URL=wss://euwest.cloud.lightpanda.io
export LIGHTPANDA_API_TOKEN="lp-..."
```

Crawl task tuning (used by firecrawl_adapter and lightpanda_adapter):

```bash
export BENCH_CRAWL_LIMIT=10   # max pages per crawl task (default 10)
export BENCH_CRAWL_DEPTH=2    # BFS depth cap (default 2)
```

### Run a single system and task

```bash
python benchmarks/harness/runner.py \
  --systems hydra \
  --tasks task_01_static_extraction \
  --runs 3 \
  --output benchmarks/results/
```

### Run the current benchmark spine

```bash
# Scorer/import sanity only; never competitive evidence
python -m benchmarks.harness.runner --suite local-smoke --dry-run --adapters hydra browser_use

# Current runnable T1-T5 smoke suite
python -m benchmarks.harness.runner --suite local-smoke --adapters hydra playwright playwright_stealth --runs 3

# Request the category-leader target suite; dry-run checks the full registry only
python -m benchmarks.harness.runner \
  --suite local-13 \
  --dry-run \
  --adapters hydra browser_use playwright_stealth crawl4ai lightpanda \
  --runs 3

# Live local-13 is the next gate; readiness stays false until adapters/targets pass
python -m benchmarks.harness.runner \
  --suite local-13 \
  --adapters hydra browser_use playwright_stealth crawl4ai lightpanda \
  --runs 3
```

Every suite payload includes `live_readiness`. Public category-leader claims
require `live_readiness.ready_for_category_leader_live_tests: true`; otherwise
the `blockers` list is the authoritative next-work list.

Current live sanity: `python -m benchmarks.harness.runner --suite local-13
--adapters hydra browser_use playwright_stealth --runs 1` emits all 13 task
rows for the subject and required local baselines. With no LLM key configured,
Hydra has 12 eligible tasks, 12 passes, 0 failures, and T4 is
`skipped_no_llm`; browser-use is `not_available` in this environment because
the package/Agent import and LLM key are absent; Playwright+H5 stealth has 9
applicable tasks, 9 passes, and Hydra-only replay/cache/parity rows marked
`n_a`, not failed. The remaining local readiness blockers are `k < 3` and
unavailable `browser_use`. These are harness sanity checks, not competitive
results, because they still lack browser-use and k>=3 evidence.

### Run all systems and tasks (N=5)

```bash
python benchmarks/harness/runner.py --all-systems --all-tasks --runs 5
```

### View results

```bash
# Pretty-print the latest local-suite summary
python -c "
import json, pathlib, sys
latest = pathlib.Path('benchmarks/results/latest.json')
if not latest.exists():
    sys.exit('No latest.json found.')
data = json.loads(latest.read_text())
print(json.dumps(data, indent=2))
"
```

Dry-run reports are clearly marked with `mode: "dry_run"`, `dry_run: true`, and
`competitive_evidence: false`. They are scorer/import checks only, not competitive
evidence. The local suite reports `pass@k` in the standard sense: at least one
successful attempt within k tries.

Each run also writes a run-specific evidence package under
`benchmarks/results/<suite_run_id>/`. `latest.json` points to that package via
`evidence_package` and the directory contains `summary.json`, `attempts.jsonl`,
`environment.json`, `llm-config.txt`, and `pip-freeze.txt`. API keys and other
secret values are recorded only as `SET` / `UNSET`, never as raw values.

Suite reports also include a `web_usability` block per adapter and a top-level
`usability_comparison` block. These compute AI-usable coverage, no-browser usable
coverage, and Hydra lift against the configured baseline directly from the current
run's task rows. Dry-run or missing-baseline comparisons are marked
`competitive_evidence: false` and must not be used as public benchmark claims.
The top-level `live_readiness` block separately answers whether the invocation is
ready for category-leader live tests. It currently blocks on incomplete live
`local-13` coverage, dry-run mode, insufficient `k`, missing required baselines,
adapters that only returned `not_available`, adapter task failures, and adapters
that produced fewer task rows than the requested suite.

---

## Competitor adapter status

| System | File | Status | Required deps / env vars |
|---|---|---|---|
| **Hydra** | `adapters.py::HydraAdapter` | Best-effort local-suite implementation; attempts local-13 replay/cache, drift, docs, adapter-parity, scrape, structured extract, and crawl paths through HydraSDK. T10 isolates parity from replay-cache state and backfills cached API-tool payloads before comparing to scrape. | `pip install -e .` from repo root |
| **browser-use** | `adapters.py::BrowserUseAdapter` | Runnable-shaped; dep-guarded; supports current beta/legacy `Agent` imports and returns `not_available` if dep or LLM key is missing | `pip install browser-use`; `BROWSER_USE_API_KEY` or `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` |
| **Playwright** | `adapters.py::PlaywrightAdapter` | Runnable local raw-browser baseline; covers local-13 browser/extraction/crawl tasks and marks Hydra-only replay/cache/adapter-parity rows `n_a` | `playwright install chromium` |
| **Playwright + H5 stealth** | `adapters.py::PlaywrightStealthAdapter` | Runnable local browser baseline with Hydra H5 fingerprint scripts and biometric navigation/input/click primitives; inherits local-13 Playwright task coverage | `playwright install chromium`; optional `BENCH_STEALTH_SEED` |
| **Crawl4AI** | `adapters.py::Crawl4AIAdapter` | Runnable-shaped; dep-guarded; covers local-13 applicable drift/docs/scrape/extract/crawl rows through `AsyncWebCrawler.arun()` and marks non-category rows `n_a` | `pip install crawl4ai` |
| **Scrapling** | `adapters.py::ScraplingAdapter` | Runnable-shaped; dep-guarded; covers local-13 applicable drift/docs/scrape/extract/crawl rows through `Fetcher` or `StealthyFetcher` and marks non-category rows `n_a` | `pip install "scrapling[fetchers]"`; optional `SCRAPLING_FETCHER=stealth` |
| **Firecrawl** | `adapters.py::FirecrawlAdapter` | Runnable-shaped; dep-guarded; covers local-13 applicable scrape/crawl/extract rows via stdlib REST `/v1/scrape`, `/v1/crawl`, and `/v1/extract`; marks non-category rows `n_a` | `FIRECRAWL_API_KEY` for cloud or `FIRECRAWL_API_URL` for self-hosted |
| **Lightpanda** | `adapters.py::LightpandaAdapter` | Runnable-shaped; drives Hydra's Lightpanda CDP backend with API-first disabled; covers local-13 applicable browser/extraction/crawl rows and marks non-category rows `n_a` | `LIGHTPANDA_CDP_URL`; Lightpanda binary or cloud token |
| **Skyvern** | TODO | Stub not wired | [TODO: wire] |
| **LaVague** | TODO | Stub not wired | [TODO: wire] |
| **AgentQL** | TODO | Stub not wired | [TODO: wire] |
| **Stagehand** | TODO | Stub not wired | [TODO: wire] |

"Runnable-shaped" means the adapter is `py_compile`-clean, has no hard import
dependencies at module level, and will return a structured result (rather than
crashing) in all code paths — including when the optional dependency is absent or
the required environment variable is unset.  A real benchmark run still requires
the dependency installed and credentials set.

---

## Adding a new adapter

1. Add a `<SystemName>Adapter` class in `benchmarks/harness/adapters.py`.
2. Implement `async run_task(self, task_spec: TaskSpec, base_url: str) -> TaskMetrics`.
3. Return `not_available` for missing optional dependencies or credentials and `n_a`
   for task categories the system genuinely does not support.
4. Add `<system_name>` to the suite adapter map and `KNOWN_SYSTEMS` in
   `benchmarks/harness/runner.py`.
5. Add a version-pinning note to `docs/benchmarks/methodology.md §2.2`.

---

## Result record schema

Every attempt writes one JSON object to `results/<run-id>/results.json`.
The schema is defined in [`benchmarks/results.schema.json`](./results.schema.json)
and documented in [methodology §5.4](../docs/benchmarks/methodology.md#54-result-record-json-schema).

Key fields:

| Field | Type | Description |
|---|---|---|
| `run_id` | string | UUID shared by all records in one harness invocation |
| `system` | enum | One of: hydra, browser_use, playwright, playwright_stealth, crawl4ai, scrapling, firecrawl, lightpanda, skyvern, lavague, agentql, stagehand |
| `task_id` | string | e.g. `task_01_static_extraction` |
| `attempt` | integer | 1-indexed attempt within the N-run set |
| `status` | enum | success / failure / timeout / error |
| `latency_s` | number | Wall-clock seconds (harness-measured, not self-reported) |
| `evaluator_pass` | boolean | Automated evaluator verdict |
| `hydra_metadata` | object\|null | Hydra-only: compile_time_s, cache_hit, drift_detected, tools_compiled |

---

## Current status

- [x] Harness skeleton (`runner.py`, `SystemAdapter` base, task loader, N-run loop)
- [x] Task definitions (`tasks/tasks.yaml`, 13 tasks: 10 original + 3 new scrape/extract/crawl)
- [x] Result schema (`results.schema.json`)
- [x] Target stack stub (`targets/docker-compose.yml`)
- [x] HydraAdapter best-effort implementation for local-smoke plus local-13 replay/cache, drift, docs, adapter-parity, scrape, extract, and crawl task paths; live `runs=1` sanity currently has 12/12 eligible passes when no LLM key is configured
- [x] BrowserUseAdapter — runnable-shaped; dep-guarded (browser-use + LLM key)
- [x] PlaywrightAdapter — runnable local raw-browser baseline with local-13 applicable-task coverage
- [x] PlaywrightStealthAdapter — runnable local baseline using Hydra H5 camouflage primitives and local-13 applicable-task coverage; live `runs=1` sanity currently has 9/9 applicable passes
- [x] Crawl4AIAdapter — runnable-shaped; dep-guarded local-13 applicable scrape/extract/crawl baseline
- [x] ScraplingAdapter — runnable-shaped; dep-guarded local-13 applicable fetch/extract/crawl baseline
- [x] FirecrawlAdapter — runnable-shaped; dep-guarded REST adapter for `/v1/scrape`, `/v1/crawl`, and `/v1/extract`
- [x] LightpandaAdapter — runnable-shaped; local-13 applicable browser/extract/crawl baseline via Hydra CDP backend when `LIGHTPANDA_CDP_URL` is set
- [x] Suite-level AI-usable / no-browser coverage and Hydra-vs-baseline lift metrics
- [ ] Stub adapters wired: skyvern, lavague, agentql, stagehand
- [x] Suite-level live-readiness gate with explicit blockers for `local-13`, dry-runs, missing baselines, low k, unavailable adapters, adapter failures, and incomplete adapter task counts
- [x] `local-13` registry and dry-run scorers for all 13 target tasks
- [x] Refapp live fixtures for local-13 product drift, docs extraction, scrape links/metadata, structured extraction, and crawl pages
- [ ] Live adapter implementations/coverage for all requested `local-13` category leaders
- [ ] Target services implemented for full live local-13 coverage beyond the stdlib refapp (static-site, api-service, auth-service, dashboard)
- [ ] Ground-truth fixtures generated: task_11_scrape_expected.json, task_13_crawl_expected.json
- [ ] Evaluator modules (exact_match, fuzzy_match, http_status)
- [ ] Benchmark Docker image (`Dockerfile.bench`)
- [ ] First real benchmark run with published results

See [docs/benchmarks/methodology.md](../docs/benchmarks/methodology.md) and
[gtm/benchmark-report.md](../gtm/benchmark-report.md) for the full roadmap.
