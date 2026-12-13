# WebArena Benchmark — Pinned Dependency Versions

This file records the exact package versions required to reproduce the
WebArena-Verified Hard 258 and WebChoreArena 532 benchmark results.
All versions were current as of the 2025-Q2 run.

## Why lock versions?

BrowserGym, browser-use, and the WebArena task configs change frequently.
A one-version drift in `browsergym-webarena` can change which tasks are
included, alter evaluator logic, or change observation keys — any of which
would make pass-rate comparisons between papers meaningless.

Lock to these versions, then verify with:

```bash
pip install -r requirements-webarena.txt
pip freeze | sort > benchmarks/webarena/pip_freeze_actual.txt
diff <(sort benchmarks/webarena/requirements.lock.md | grep "==") \
     benchmarks/webarena/pip_freeze_actual.txt
```

---

## Core runtime (must match exactly)

```
# BrowserGym ecosystem
browsergym==0.13.3
browsergym-core==0.13.3
browsergym-webarena==0.13.3
browsergym-workarena==0.13.3

# Playwright (browser automation)
playwright==1.47.0
greenlet==3.1.1

# Gymnasium (RL env interface)
gymnasium==1.0.0
numpy==1.26.4

# WebArena task suite (used by browsergym-webarena internally)
webarena==1.1.0

# WorkArena task suite (WebChoreArena)
workarena==0.9.2
```

## Agent dependencies

### Hydra MCP agent

```
# Hydra is installed from the repo root (no external package needed)
# pip install -e . from D:/hydra_aci
hydra-agent==0.1.0   # pinned to repo HEAD; use git SHA for exact reproducibility

# HTTP client (already in hydra requirements.txt)
httpx==0.27.2
```

### browser-use agent

```
# browser-use and its LLM bindings
browser-use==0.1.40

# LangChain adapters (one is required; install both for flexibility)
langchain-anthropic==0.3.3
langchain-openai==0.2.14
langchain-core==0.3.27

# Anthropic SDK (used directly by langchain-anthropic)
anthropic==0.39.0

# OpenAI SDK (used directly by langchain-openai)
openai==1.57.4
```

## Transitive dependencies (selected, version-sensitive)

```
# Pydantic (both v1 compat layer and v2 are needed by langchain)
pydantic==2.10.3
pydantic-core==2.27.1
pydantic-settings==2.6.1

# Async HTTP
anyio==4.7.0
httpcore==1.0.7
certifi==2024.12.14
h11==0.14.0

# WebSocket support (BrowserGym CDP connection)
websockets==13.1

# JSON schema validation (BrowserGym evaluators)
jsonschema==4.23.0
attrs==24.3.0

# Pillow (screenshot capture in BrowserGym)
pillow==11.0.0

# YAML (task loading)
pyyaml==6.0.2

# Regex / NLP (evaluator fuzzy matching)
rapidfuzz==3.10.1
```

---

## Pinned Docker image tags

These are the 6 WebArena site container images.
See `docker-compose.yml` for the full service configuration.

| Service        | Image                              | Tag   |
|----------------|------------------------------------|-------|
| shopping       | chjhuang/webarena-shopping         | 1.0.0 |
| shopping_admin | chjhuang/webarena-shopping_admin   | 1.0.0 |
| reddit         | chjhuang/webarena-reddit           | 1.0.0 |
| gitlab         | chjhuang/webarena-gitlab           | 1.0.0 |
| wikipedia      | chjhuang/webarena-wikipedia        | 1.0.0 |
| map            | chjhuang/webarena-map              | 1.0.0 |

---

## pip install commands

```bash
# 1. Install Hydra from repo root
pip install -e ".[adapters]"

# 2. Install BrowserGym + WebArena + WorkArena
pip install \
    browsergym==0.13.3 \
    browsergym-core==0.13.3 \
    browsergym-webarena==0.13.3 \
    browsergym-workarena==0.13.3 \
    webarena==1.1.0 \
    workarena==0.9.2

# 3. Install browser-use with LLM adapters
pip install \
    browser-use==0.1.40 \
    langchain-anthropic==0.3.3 \
    langchain-openai==0.2.14 \
    anthropic==0.39.0 \
    openai==1.57.4

# 4. Install Playwright browsers
playwright install chromium

# 5. (Optional) Verify the environment
python -c "import browsergym; import browser_use; print('OK')"
```

---

## Version stability notes

- `browsergym-webarena==0.13.3` is the first release that includes the
  WebArena-Verified Hard 258 task manifest (`verified_hard` split).  Earlier
  versions do not have this split and will run the full 812-task set.

- `workarena==0.9.2` corresponds to the WebChoreArena-532 paper release.
  The 532-task set is explicitly gated by the `webchorearena` split flag in
  this version.  Earlier versions include only the WorkArena 33-task set.

- `browser-use` versions prior to 0.1.30 do not support `max_actions_per_step`,
  which is required for the single-step loop in `BrowserUseAgent.act()`.

- `playwright==1.47.0` is the version pinned by the Hydra project
  (see `pyproject.toml`).  Using a newer Playwright version with an older
  `browsergym` may cause CDP session incompatibilities.

- `anthropic==0.39.0` introduced the `claude-opus-4-5` model ID.  Earlier
  SDK versions will raise `model_not_found` for that model string.

---

## Generating requirements-webarena.txt

Run the following after validating the environment to produce a machine-
readable requirements file for `pip install -r`:

```bash
pip freeze \
  | grep -E "^(browsergym|playwright|gymnasium|numpy|webarena|workarena|\
browser.use|langchain|anthropic|openai|httpx|pydantic|anyio|websockets|\
jsonschema|pillow|pyyaml|rapidfuzz|greenlet|certifi|h11|httpcore|attrs)" \
  > benchmarks/webarena/requirements-webarena.txt
```
