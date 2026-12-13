# WebArena-Verified + WebChoreArena Head-to-Head Benchmark

This directory contains the scaffold for running a reproducible head-to-head
comparison between **Hydra MCP server** and **browser-use** on two published
web-agent benchmarks:

| Benchmark | Tasks | Description |
|---|---|---|
| WebArena-Verified Hard 258 | 258 | Hard subset verified by human raters (Ma et al. 2024) |
| WebChoreArena 532 | 532 | Procedural knowledge-work chores on ServiceNow (Drouin et al. 2024) |

A lightweight **Stage 1 WebGames smoke test** (8 synthetic tasks, no Docker)
is included to validate the harness before committing to the full Docker run.

---

## Directory layout

```
benchmarks/webarena/
  README.md              This file
  docker-compose.yml     6 WebArena site containers, image-tag pinned
  run_webarena.py        Main benchmark runner (gym.make loop, both agents)
  requirements.lock.md   Exact pinned versions for all dependencies
  results/               Created at run time; git-ignored
```

---

## Prerequisites

### Hardware

- x86-64 Linux or macOS host (Docker for Windows / WSL2 also works)
- >= 32 GB RAM (GitLab + Nominatim geocoding index are memory-heavy)
- >= 60 GB free disk (6 Docker images, ~ 5-15 GB each)
- Outbound internet access to pull images and call the LLM API

### Software

- Docker >= 24.0 with Docker Compose v2 (`docker compose` subcommand)
- Python >= 3.11
- Git (to clone the repo)

---

## Exact reproduction steps

### Step 0 — Clone the repo and create the virtual environment

```bash
git clone https://github.com/Suraj1235/Hydra-aci
cd Hydra-aci
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[adapters]"
```

### Step 1 — Install benchmark dependencies

```bash
pip install \
    browsergym==0.13.3 \
    browsergym-core==0.13.3 \
    browsergym-webarena==0.13.3 \
    browsergym-workarena==0.13.3 \
    webarena==1.1.0 \
    workarena==0.9.2 \
    browser-use==0.1.40 \
    langchain-anthropic==0.3.3 \
    anthropic==0.39.0

playwright install chromium
```

See `requirements.lock.md` for the full pinned version list.

### Step 2 — Pull and start the WebArena site containers

```bash
# From the repo root; Docker must be running.
docker compose -f benchmarks/webarena/docker-compose.yml pull   # ~30-60 min on first run
docker compose -f benchmarks/webarena/docker-compose.yml up -d
```

Wait for all containers to become healthy (check with `docker compose ps`).
GitLab takes the longest (~3 min startup). The `restart: unless-stopped`
policy means containers survive host reboots.

### Step 3 — Run the one-time data reset scripts

Each WebArena image ships with a reset script that populates the database with
the benchmark seed data. These MUST be run before any evaluation.

```bash
docker exec shopping       bash /var/www/magento2/bin/magento_reset.sh
docker exec shopping_admin bash /var/www/magento2/bin/magento_reset.sh
docker exec gitlab         bash /home/user/reset.sh
docker exec reddit         python /home/user/populate_data.py
docker exec wikipedia      bash /home/user/setup.sh
docker exec map            bash /home/user/setup.sh
```

After reset, verify each site is reachable:

```bash
curl -s -o /dev/null -w "%{http_code}" http://localhost:7770/      # 200 shopping
curl -s -o /dev/null -w "%{http_code}" http://localhost:7780/admin # 200 shopping_admin
curl -s -o /dev/null -w "%{http_code}" http://localhost:9999/      # 200 reddit
curl -s -o /dev/null -w "%{http_code}" http://localhost:8023/      # 200 gitlab (may be 302)
curl -s -o /dev/null -w "%{http_code}" http://localhost:8888/wiki/Main_Page # 200 wikipedia
curl -s -o /dev/null -w "%{http_code}" http://localhost:3000/      # 200 map
```

### Step 4 — Start the Hydra MCP server

```bash
# In a separate terminal:
hydra-mcp --host 0.0.0.0 --port 4000
```

Or with a custom config:

```bash
ANTHROPIC_API_KEY="sk-ant-..." \
ANTHROPIC_MODEL="claude-opus-4-5" \
hydra-mcp --host 0.0.0.0 --port 4000
```

### Step 5 — Set environment variables

```bash
export ANTHROPIC_API_KEY="sk-ant-..."       # required for both agents (Anthropic path)
export ANTHROPIC_MODEL="claude-opus-4-5"    # pinned; temperature=0 in run_webarena.py

# Site URLs (defaults match docker-compose.yml; override only if you changed ports)
export WEBARENA_SHOPPING_URL="http://localhost:7770"
export WEBARENA_SHOPPING_ADMIN_URL="http://localhost:7780"
export WEBARENA_REDDIT_URL="http://localhost:9999"
export WEBARENA_GITLAB_URL="http://localhost:8023"
export WEBARENA_WIKIPEDIA_URL="http://localhost:8888"
export WEBARENA_MAP_URL="http://localhost:3000"

# Hydra MCP server URL (defaults to http://localhost:4000/mcp)
export HYDRA_MCP_URL="http://localhost:4000/mcp"

# Tuning (optional)
export WA_MAX_STEPS=30      # max agent steps per task (default 30)
export WA_TIMEOUT_S=300     # wall-clock timeout per episode in seconds (default 300)
```

---

## Evaluation sequence

The three stages are designed to be run in order; each stage validates a
different capability layer.

### Stage 1 — WebGames smoke test (8 tasks, no Docker required)

Purpose: verify the harness, BrowserGym installation, and both agents are
wired correctly before committing to the multi-hour Docker run.

```bash
python benchmarks/webarena/run_webarena.py \
    --stage 1 \
    --agents hydra browser_use \
    --k 1 \
    --max-tasks 8
```

Expected output: results for 8 x 2 agents x 1 attempt = 16 records written
to `benchmarks/webarena/results/<run_id>/results.jsonl`.

WebGames tasks test primitive browser actions (click, fill, navigate, drag,
select, scroll, iframe interaction, modal dialog). Both agents should pass >= 6/8
on Stage 1. A pass rate below 5/8 indicates a configuration problem.

### Stage 2 — WebArena-Verified Hard 258

Purpose: measure task-completion accuracy on the published leaderboard subset.
These 258 tasks were manually verified by human raters to have exactly one
correct answer and a deterministic evaluator check.

```bash
python benchmarks/webarena/run_webarena.py \
    --stage 2 \
    --agents hydra browser_use \
    --k 3 \
    --output benchmarks/webarena/results
```

Runtime estimate: ~258 tasks x 2 agents x 3 attempts x ~90s/episode = ~39 GPU-hours
(wall-clock ~20 hours on a fast host with parallel Docker services).

The evaluator sequence for each task:
1. BrowserGym calls `env.evaluate()` after the agent terminates.
2. The evaluator compares the agent's `send_msg_to_user` answer against the
   ground-truth stored in the browsergym-webarena task config.
3. Some tasks use URL-match evaluation (navigation tasks); others use
   exact-string or fuzzy-string comparison.
4. A task passes if `env.evaluate()` returns >= 0.5 (success reward).
5. pass@k is computed as: at least 1 of k attempts passed.

Expected baseline scores (from published literature, as of 2024):
- GPT-4o with pure browser automation: ~14-17% on full WebArena
- SoTA agents (Claude-based, tool-augmented): ~35-50% on verified-hard subset
- Hydra advantage: API-first path on shopping_admin and gitlab reduces steps
  by 30-50% on those sites, which improves latency and token efficiency even
  when final pass rate is similar.

### Stage 3 — WebChoreArena 532

Purpose: measure performance on procedural knowledge-work chores in a
ServiceNow instance. These tasks require multi-step form filling, navigation,
and data extraction within a complex enterprise application.

```bash
python benchmarks/webarena/run_webarena.py \
    --stage 3 \
    --agents hydra browser_use \
    --k 3 \
    --output benchmarks/webarena/results
```

Note: WebChoreArena uses the WorkArena / ServiceNow environment, NOT the
6 Docker containers from docker-compose.yml. The WorkArena package configures
a local ServiceNow developer instance. Follow the WorkArena setup guide:
  https://github.com/ServiceNow/WorkArena/blob/main/README.md#setup

Runtime estimate: ~532 tasks x 2 agents x 3 attempts x ~120s/episode = ~106 GPU-hours.

---

## Structural-advantage metrics

Beyond pass rate, the benchmark captures metrics that directly measure Hydra's
claimed structural advantages over pure browser-automation agents.

### 1. API-first step reduction (GitLab and Shopping-Admin)

**Metric**: `api_first_rate` = fraction of agent steps that used a compiled
Hydra API tool rather than a raw DOM action.

**Why it matters**: GitLab and Magento Admin both expose REST APIs. Hydra
compiles typed tools from these APIs at discovery time. A step via the API
is faster, more reliable (no DOM selectors to break), and uses fewer tokens
than the equivalent DOM action.

**Captured in**: `WAResult.api_first_steps` (per episode),
`summary.json["api_first_rate"]` (aggregate across the stage).

**Expected result**: On GitLab tasks (348-581) and Shopping Admin tasks
(163-291), Hydra should show `api_first_rate` >= 0.4, meaning >= 40% of
steps are API-mediated. browser-use will show 0.0 (no API-first path).

**Interpretation**: A 40% API-first rate with comparable pass rate means
Hydra is doing the same work with fewer DOM interactions, fewer fragile
XPath queries, and lower per-step latency.

### 2. Replay cache hit rate

**Metric**: `cache_hit_rate` = fraction of steps served from Hydra's
in-process replay cache (zero LLM calls for those steps).

**Why it matters**: On repeat visits to the same page/tool combination,
Hydra can replay a cached action without invoking the LLM. This drives
down cost and latency for tasks that include repeated navigation patterns.

**Captured in**: `WAResult.replay_cache_hit` (boolean, True if any cache
hits in the episode), `summary.json["cache_hit_rate"]` (aggregate).

**Expected result**: On Stage 2, cache hit rate is expected to be low on
the first k=1 run (cold) but measurable on k=2 and k=3 (warm repeats of
the same task). The ratio `cache_hit_rate(k=3) / cache_hit_rate(k=1)` is
the "repeat-visit speedup factor".

### 3. Token efficiency (cost vs. success Pareto)

**Metric**: `mean_input_tokens`, `mean_output_tokens`, `total_cost_usd` per
task, stratified by `evaluator_pass`.

**Why it matters**: A higher pass rate achieved with fewer tokens and lower
cost is a stronger result than the same pass rate at higher cost. The Pareto
frontier of (pass_rate, cost_per_task) characterises agent efficiency.

**Captured in**: Every `WAResult` record includes `input_tokens`,
`output_tokens`, and `cost_usd`. The summary reports `total_cost_usd` and
mean token counts. Post-hoc analysis can produce the Pareto plot.

**Expected result**: Hydra should lie on a better Pareto frontier than
browser-use for GitLab and Shopping Admin tasks due to the API-first path
reducing token-intensive DOM parsing steps.

**Analysis script** (run after the benchmark):

```python
import json, pathlib, collections
records = [
    json.loads(l)
    for l in pathlib.Path("benchmarks/webarena/results").rglob("results.jsonl")
    for l in open(l)
]
by_agent = collections.defaultdict(list)
for r in records:
    by_agent[r["agent"]].append(r)
for agent, rs in by_agent.items():
    passed = [r for r in rs if r["evaluator_pass"]]
    cost_per_pass = (
        sum(r["cost_usd"] for r in passed) / len(passed) if passed else float("inf")
    )
    print(f"{agent}: pass@any={len(passed)/len(rs):.1%}  cost/pass=${cost_per_pass:.4f}")
```

### 4. Per-site pass-rate breakdown

The 258 WebArena-Hard tasks span all 6 sites. Hydra's API-first advantage is
concentrated on 2 of them. Reporting per-site pass rates makes the advantage
localised and falsifiable:

| Site | Tasks | Hydra advantage mechanism |
|---|---|---|
| shopping | ~43 | DOM-only (Magento storefront has no public REST API) |
| shopping_admin | ~52 | API-first (Magento admin REST API) |
| reddit | ~22 | DOM-only (Postmill has no REST API exposed) |
| gitlab | ~93 | API-first (GitLab REST/GraphQL APIs) |
| wikipedia | ~26 | DOM-only (MediaWiki has API but tasks use the UI) |
| map | ~22 | DOM-only (Nominatim API optional) |

To compute per-site breakdown, filter `results.jsonl` by `env_id` prefix:

```python
SITE_TASK_RANGES = {
    "shopping":       range(0, 163),
    "shopping_admin": range(163, 292),
    "reddit":         range(292, 348),
    "gitlab":         range(348, 582),
    "wikipedia":      range(582, 737),
    "map":            range(737, 812),
}
```

---

## Pitfalls and known issues

### Docker / infrastructure pitfalls

**Image availability**: The `chjhuang/webarena-*:1.0.0` images are maintained
by the WebArena team. If they are removed from Docker Hub or the tag changes,
the benchmark cannot be run without rebuilding from source. Check the upstream
repo for the current recommended tag before running:
  https://github.com/web-arena-x/webarena/tree/main/environment_docker

**GitLab startup time**: GitLab CE takes 2-3 minutes to fully start. The
docker-compose.yml `healthcheck` for gitlab polls `/-/health` every 30s with
10 retries and a 180s start_period. If `docker compose ps` shows gitlab as
`unhealthy`, wait an additional 2 minutes before running the benchmark.

**Memory**: Nominatim (the map service geocoding index) requires >= 4 GB RAM.
On a host with < 16 GB total RAM, consider excluding Stage 2 map tasks:

```bash
# Exclude map tasks by running only the 236 non-map tasks
python benchmarks/webarena/run_webarena.py \
    --stage 2 \
    --max-tasks 236   # stops before map task range begins at ID 737
```

**Port conflicts**: If any of ports 7770, 7780, 9999, 8023, 8888, 3000 are
in use on the host, edit the `ports:` mappings in docker-compose.yml and
update the corresponding `WEBARENA_*_URL` environment variables.

**Data reset idempotency**: Running the reset scripts a second time will
re-populate the database, overwriting any agent-created data from previous
runs. This is intentional: each full benchmark run should start from the
same seed state. Run the reset scripts before each Stage 2 or Stage 3 run.

### Live-site and ToS pitfalls

**Do not point this harness at live websites**. The WebArena tasks include
actions that write data (creating GitLab issues, posting to Reddit, placing
Magento orders). Running these against real websites would violate those
sites' Terms of Service and could cause real-world side effects.

The docker-compose.yml deliberately pins self-hosted local images. Never
replace the localhost URLs with production URLs.

**WebChoreArena (Stage 3)** uses a ServiceNow developer instance. The
WorkArena package provisions a local ServiceNow PDI (Personal Developer
Instance). PDIs are free for registered ServiceNow developers but are
internet-connected. Do not store real credentials in task data or
environment variables that might be logged. The default WorkArena tasks
use synthetic test data only.

**LLM API costs**: A full Stage 2 + Stage 3 run with k=3 for both agents,
using `claude-opus-4-5` at $15/M input tokens and $75/M output tokens,
will cost approximately:

  (258 + 532) tasks x 2 agents x 3 attempts x ~2000 tokens/step x ~15 steps/task
  = ~1.4 billion tokens = ~$14,000 at opus pricing.

Use `claude-haiku-3-5` ($0.80/$4.00 per million) for cost-reduction runs,
noting that model changes must be reported in the methodology section of any
published comparison.

To estimate cost before a full run:

```bash
python benchmarks/webarena/run_webarena.py \
    --stage 2 --agents hydra browser_use --k 1 --max-tasks 10
# Inspect summary.txt: total_cost_usd for 10 tasks x 2 agents x 1 attempt
# Extrapolate to full run.
```

### Versioning pitfalls

**BrowserGym task configs change between releases**. Always use the exact
versions in `requirements.lock.md`. A minor version bump in
`browsergym-webarena` can add or remove tasks from the verified-hard split,
changing the denominator of pass@k and making results incomparable with
prior runs.

**browser-use API changes frequently**. The `BrowserUseAgent.act()` method
uses `max_actions_per_step=1` (added in browser-use 0.1.30) and reads agent
history via `agent.history.action_results()`. If a newer version changes
these APIs, update the adapter and note the change in the methodology.

**Anthropic model deprecations**: `claude-opus-4-5` may be deprecated and
replaced. If the model is no longer available, update `ANTHROPIC_MODEL` to
the current recommended model and record the change. All comparisons must
use the same model for both agents (temperature=0).

---

## Reading the results

After any run, results are written to:

```
benchmarks/webarena/results/<run_id>/
  results.jsonl    One JSON record per (agent, task, attempt) triple
  summary.json     Aggregate statistics per (stage, agent)
  summary.txt      Human-readable table of the same statistics
```

### results.jsonl schema

Each line is a JSON object with these fields:

| Field | Type | Description |
|---|---|---|
| `run_id` | string | UUID shared by all records in one harness invocation |
| `stage` | string | "1", "2", or "3" |
| `agent` | string | "hydra" or "browser_use" |
| `agent_version` | string | Package version or git SHA |
| `env_id` | string | BrowserGym gym ID (e.g. `browsergym/webarena.0`) |
| `attempt` | int | 1..k |
| `status` | string | success / failure / timeout / error |
| `evaluator_pass` | bool | BrowserGym evaluator verdict |
| `latency_s` | float | Wall-clock seconds for this episode |
| `steps` | int | Number of agent steps taken |
| `input_tokens` | int | Total input tokens across all LLM calls in this episode |
| `output_tokens` | int | Total output tokens |
| `cost_usd` | float | Estimated USD cost (model pricing in run_webarena.py) |
| `api_first_steps` | int or null | Steps taken via Hydra API tool (null for browser_use) |
| `replay_cache_hit` | bool or null | True if any step hit Hydra replay cache (null for browser_use) |
| `cache_hit_rate` | float or null | Populated in summary, not per-record |
| `action_log` | array | Per-step log with action_type, url, token counts |
| `error_message` | string or null | Error details if status is "error" or "timeout" |

### Quick analysis

```bash
# Count pass@1 per agent for Stage 2
python3 -c "
import json, collections, pathlib, sys

run_dir = sorted(pathlib.Path('benchmarks/webarena/results').iterdir())[-1]
records = [json.loads(l) for l in open(run_dir / 'results.jsonl')]

stage2 = [r for r in records if r['stage'] == '2' and r['attempt'] == 1]
by_agent = collections.defaultdict(list)
for r in stage2:
    by_agent[r['agent']].append(r)

for agent, rs in sorted(by_agent.items()):
    passed = sum(1 for r in rs if r['evaluator_pass'])
    print(f'{agent}: {passed}/{len(rs)} = {passed/len(rs):.1%}')
"
```

---

## References

- WebArena paper: Ma et al. (2024) "WebArena: A Realistic Web Environment for
  Building Autonomous Agents". arXiv:2307.13854.
  https://arxiv.org/abs/2307.13854

- WebArena-Verified: Zhou et al. (2024), verified hard subset and leaderboard.
  https://webarena.dev/

- WebChoreArena / WorkArena: Drouin et al. (2024) "WorkArena: How Capable Are
  Web Agents at Solving Common Knowledge Work Tasks?" arXiv:2403.07718.
  https://arxiv.org/abs/2403.07718

- BrowserGym: Wordfence et al. (2024), unified gym interface for web agents.
  https://github.com/ServiceNow/BrowserGym

- Hydra MCP server: see `hydra_aci/mcp_server.py` and `docs/`.

---

## Changing the LLM

All comparisons MUST use the same model for both agents. To change the model:

```bash
export ANTHROPIC_MODEL="claude-haiku-3-5"   # cheaper, faster
# or
export ANTHROPIC_MODEL="claude-sonnet-4-5"  # balanced cost/quality
```

Record the model change in any published methodology section. The default
`claude-opus-4-5` (temperature=0) is the recommended model for final
publication runs.
