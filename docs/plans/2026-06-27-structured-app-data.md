# Structured App Data Implementation Plan

> **For Codex:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Discover and query embedded structured app payloads so Hydra can satisfy read/extract goals without using a human UI when sites expose framework hydration data or JSON-LD.

**Architecture:** Head 1 scans the already-fetched root HTML for bounded, redacted app data sources and emits `static_data_query` tools. `ActionExecutor` handles those tools locally, and the SDK API-first path treats them as structured no-browser actions next to `api_call` and `mcp_call`.

**Tech Stack:** Python stdlib (`json`, `html`, `re`), existing `hydra_aci.structured_logging.redact_secrets`, Head 1 scout, ActionExecutor, HydraSDK.

---

## Task 1: Head 1 Extraction Tests

**Files:**
- Modify: `tests/test_head1_scout_deep.py`
- Modify: `tests/test_scout_discovery.py`

**Step 1: Write failing helper tests**

Add tests for:
- `_extract_app_data_sources()` parsing `__NEXT_DATA__`.
- `_extract_app_data_sources()` parsing JSON-LD.
- `_build_app_data_tools()` emitting `static_data_query` tools with redacted sensitive keys.

**Step 2: Write failing root discovery contract test**

Extend the Scout result-shape tests with `app_data_sources`, and add a `_discover_from_root()` test that verifies app-data sources and fallback tools are populated from mocked root HTML.

**Step 3: Verify red**

Run:

```bash
python -m pytest tests/test_head1_scout_deep.py::TestAppDataExtraction tests/test_scout_discovery.py::TestProtocolScoutResultKeys tests/test_scout_discovery.py::TestDiscoverFromRoot::test_app_data_sources_populated -q
```

Expected: import errors or assertion failures because the helpers and result keys do not exist yet.

## Task 2: Head 1 Implementation

**Files:**
- Modify: `hydra_aci/heads/head1_scout.py`

**Step 1: Add helper functions**

Implement:
- `_bounded_app_data(value, depth=0, max_depth=5, max_list=20, max_string=1000)`
- `_extract_json_script_by_id(html, script_id)`
- `_extract_json_ld_scripts(html, base_url)`
- `_extract_app_data_sources(html, base_url)`
- `_build_app_data_tools(sources)`

**Step 2: Wire root discovery**

Initialize `results["app_data_sources"] = []` in `scout()`. In `_discover_from_root()`, append extracted sources and extend `fallback_tools` with app-data tools.

**Step 3: Verify green**

Run the red command again and expect PASS.

## Task 3: Executor and SDK Tests

**Files:**
- Modify: `tests/test_executor_hardening.py`
- Modify: `tests/test_sdk.py`

**Step 1: Write failing executor tests**

Add tests proving `static_data_query`:
- returns a dotted-path value.
- returns bounded matches for a text query.

**Step 2: Write failing SDK API-first test**

Add a test proving `_try_api_first()` executes a relevant `static_data_query` tool without launching a browser.

**Step 3: Verify red**

Run:

```bash
python -m pytest tests/test_executor_hardening.py::TestStaticDataQuery tests/test_sdk.py::test_api_first_uses_static_data_query_tools_without_browser -q
```

Expected: failures because `static_data_query` is not handled and SDK does not consider it no-browser callable.

## Task 4: Executor and SDK Implementation

**Files:**
- Modify: `hydra_aci/action_executor.py`
- Modify: `hydra_aci/sdk.py`

**Step 1: Add executor action**

Route `action == "static_data_query"` to `_static_data_query(meta, arguments)`.

**Step 2: Implement query behavior**

Support:
- no args: return the full bounded payload.
- `path`: dotted path with numeric list indexes.
- `query`: recursive shallow key/value matches capped at 25.

**Step 3: Extend API-first action set**

Include `static_data_query` in the SDK direct structured-call action set.

**Step 4: Verify green**

Run the red command again and expect PASS.

## Task 5: Documentation and Full Verification

**Files:**
- Modify: `README.md`
- Modify: `docs/architecture.md`
- Modify: `docs/api.md`
- Modify: `docs/comparison.md`
- Modify: `docs/integrations/README.md`

**Step 1: Document the capability**

Describe embedded app data discovery as a structured-surface fallback between explicit APIs and browser UI control.

**Step 2: Run targeted tests**

```bash
python -m pytest tests/test_head1_scout_deep.py tests/test_scout_discovery.py tests/test_executor_hardening.py tests/test_sdk.py -q
```

**Step 3: Run full suite**

```bash
python -m pytest -q
```

Expected: all tests pass; existing unrelated warnings may remain.
