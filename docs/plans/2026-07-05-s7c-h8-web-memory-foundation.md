# H8 Web Memory Foundation Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Promote H8 from profile/cache/replay storage into first-class web memory for auth patterns, verified workflows, crawl maps, drift fingerprints, and stable id remapping.

**Architecture:** Keep ownership inside `hydra_aci/heads/head8_archive.py`: H8 stores memory records and enforces redaction invariants, while SDK/MCP expose thin management surfaces. This foundation adds durable tables and APIs without changing execution routing yet; later slices can make H1/H5/H6/H7 consult the stored records during live mounts.

**Tech Stack:** Python stdlib, SQLite, JSON payloads with redaction checks, pytest.

---

### Task 1: H8 Memory Tables And Redaction

**Files:**
- Modify: `hydra_aci/heads/head8_archive.py`
- Test: `tests/test_archive_replay.py`

**Step 1: Write failing tests**

Add tests for:
- `test_h8_auth_patterns_never_store_secret_values`
- `test_h8_verified_workflow_survives_refresh_via_stable_id`
- `test_h8_crawl_map_persists_and_merges_across_mounts`
- `test_h8_drift_fingerprint_detects_schema_change`
- `test_capability_id_rotates_and_maps_on_drift`
- `test_h8_export_import_roundtrip`
- `test_h8_forget_erases_all_domain_state`

**Step 2: Run tests to verify red**

Run:

```powershell
python -m pytest tests\test_archive_replay.py::TestH8WebMemoryFoundation -q
```

Expected: fail because memory APIs do not exist.

**Step 3: Implement minimal H8 APIs**

Add SQLite tables:
- `h8_auth_patterns(domain, pattern_name, pattern_json, updated_at)`
- `h8_verified_workflows(domain, workflow_id, workflow_json, updated_at)`
- `h8_crawl_maps(domain, map_json, updated_at)`
- `h8_drift_fingerprints(domain, capability_id, fingerprint_json, stale, updated_at)`
- `h8_id_maps(domain, old_id, current_id, reason, updated_at)`

Add methods:
- `save_auth_pattern`, `get_auth_patterns`
- `save_verified_workflow`, `get_verified_workflows`
- `save_crawl_map`, `get_crawl_map`
- `save_drift_fingerprint`, `detect_capability_drift`
- `map_capability_id`, `current_capability_id`
- `export_memory`, `import_memory`, `forget_domain`, `memory_stats`

Reject payloads containing `[REDACTED]` or secret-looking keys/values before persistence.

**Step 4: Run tests green**

Run:

```powershell
python -m pytest tests\test_archive_replay.py::TestH8WebMemoryFoundation -q
```

Expected: pass.

### Task 2: SDK Memory Facade

**Files:**
- Modify: `hydra_aci/sdk.py`
- Test: `tests/test_sdk.py`
- Docs: `docs/api.md`

**Step 1: Write failing tests**

Add tests that `HydraSDK.memory` exposes `forget(domain)`, `export(domain)`, `import_(bundle)`, and `stats()` and delegates to H8 without exposing secrets.

**Step 2: Implement thin facade**

Add a small `HydraMemoryFacade` owned by `HydraSDK` that wraps H8 methods. It must not contain storage logic.

**Step 3: Verify**

Run:

```powershell
python -m pytest tests\test_sdk.py::test_sdk_memory_facade_exports_imports_and_forgets_domain -q
```

### Task 3: MCP Memory Tool

**Files:**
- Modify: `hydra_aci/mcp_engine.py`
- Test: `tests/test_mcp_engine.py`
- Docs: `docs/api.md`

**Step 1: Write failing tests**

Add a test that `tools/list` includes `hydra_memory`, and that `hydra_memory` supports `stats`, `export`, and `forget` actions with redaction-safe JSON.

**Step 2: Implement MCP wrapper**

Add static tool `hydra_memory` with action enum `stats|export|forget`. Do not implement import over MCP in this foundation unless a follow-up test proves a bounded payload shape.

**Step 3: Verify**

Run:

```powershell
python -m pytest tests\test_mcp_engine.py::test_realtime_mcp_engine_exposes_h8_memory_tool -q
```

### Task 4: Docs And Regression

**Files:**
- Create: `docs/h8-web-memory.md`
- Modify: `docs/architecture.md`
- Modify: `docs/capability-compiler.md`
- Modify: `docs/api.md`

**Verification:**

```powershell
python -m pytest tests\test_archive_replay.py::TestH8WebMemoryFoundation tests\test_sdk.py::test_sdk_memory_facade_exports_imports_and_forgets_domain tests\test_mcp_engine.py::test_realtime_mcp_engine_exposes_h8_memory_tool -q
python -m py_compile hydra\heads\head8_archive.py hydra\sdk.py hydra\mcp_engine.py
git diff --check
```

This foundation does not complete all of §7-C. It establishes the durable H8 storage and public management surface. Later work still needs live remount integration: H1/H5/H6 should consult auth patterns, H4 should use drift fingerprints during refresh, and the route planner should prefer verifier-backed workflows.
