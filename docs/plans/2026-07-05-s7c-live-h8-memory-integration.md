# Live H8 Memory Integration Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Make H8 web memory participate in live Hydra mounts and cached capability validation instead of remaining passive storage.

**Architecture:** Keep H8 as the storage/validation owner and the SDK as the lifecycle coordinator. On mount/cache restore, SDK hydrates redaction-safe H8 memory into the session so H1/H5/H6/H4-facing paths can consume it; on capability sync/archive, SDK persists per-capability drift fingerprints and uses those fingerprints to reject stale cached catalogs when the cached capability shape no longer matches H8 memory.

**Tech Stack:** Python stdlib, existing `HydraSDK`, `KnowledgeArchive`, canonical capability dicts, pytest.

---

### Task 1: Hydrate H8 Memory Into Mounted Sessions

**Files:**
- Modify: `hydra_aci/sdk.py`
- Test: `tests/test_sdk.py`

**Step 1: Write failing test**

Add `test_mount_cache_hit_hydrates_h8_web_memory_into_session`. Seed H8 with an auth pattern, workflow, crawl map, drift fingerprint, and id map. Force `export_dynamic_tools()` down the cache-hit path. Assert the session receives `h8_memory` with all records and the returned `mount()` payload includes `h8_memory_summary`.

**Step 2: Run red**

```powershell
python -m pytest tests\test_sdk.py::test_mount_cache_hit_hydrates_h8_web_memory_into_session -q
```

Expected: fail because SDK does not hydrate H8 web memory.

**Step 3: Implement**

Add `HydraSDK._hydrate_session_h8_memory(session, domain) -> dict`. It should read `get_auth_patterns`, `get_verified_workflows`, `get_crawl_map`, `get_drift_fingerprints`, and id-map/export data from H8, store only redaction-safe records under `session["h8_memory"]`, and return compact counts for `session["h8_memory_summary"]`.

### Task 2: Persist Capability Drift Fingerprints

**Files:**
- Modify: `hydra_aci/sdk.py`
- Test: `tests/test_sdk.py`

**Step 1: Write failing test**

Add `test_sync_session_capabilities_persists_h8_drift_fingerprints`. Build a session with canonical capabilities and call `_sync_session_capabilities()`. Assert H8 has one drift fingerprint per capability id.

**Step 2: Run red**

```powershell
python -m pytest tests\test_sdk.py::test_sync_session_capabilities_persists_h8_drift_fingerprints -q
```

Expected: fail because capability sync does not write H8 drift fingerprints.

**Step 3: Implement**

Add a deterministic helper `_capability_drift_fingerprint(capability)` that hashes input schema, output schema, source type, side effect, verifier, and redaction-safe identity/meta. Persist via `archive.save_drift_fingerprint(domain, capability_id, fingerprint)` after `_sync_session_capabilities()` and before archive save.

### Task 3: Reject Stale Cached Capabilities

**Files:**
- Modify: `hydra_aci/sdk.py`
- Test: `tests/test_sdk.py`

**Step 1: Write failing test**

Add `test_export_dynamic_tools_rejects_cache_when_h8_capability_fingerprint_drifted`. Seed a cached profile whose capability shape conflicts with an H8 drift fingerprint. Assert `export_dynamic_tools()` does not take the cache-hit path and launches/recompiles.

**Step 2: Implement**

Add `_cached_capabilities_match_h8_memory(domain, cached_profile) -> bool`. It should compare each cached capability fingerprint against H8 using `detect_capability_drift`. If drift is detected, do not return cached tools from `_check_cache()`.

### Task 4: Docs And Verification

**Files:**
- Modify: `docs/h8-web-memory.md`
- Modify: `docs/architecture.md`
- Modify: `docs/capability-compiler.md`

**Verification:**

```powershell
python -m pytest tests\test_sdk.py::test_mount_cache_hit_hydrates_h8_web_memory_into_session tests\test_sdk.py::test_sync_session_capabilities_persists_h8_drift_fingerprints tests\test_sdk.py::test_export_dynamic_tools_rejects_cache_when_h8_capability_fingerprint_drifted -q
python -m pytest tests\test_capabilities.py tests\test_archive_replay.py tests\test_sdk.py tests\test_mcp_engine.py tests\test_mcp_server.py -q
python -m py_compile hydra\sdk.py hydra\heads\head8_archive.py
git diff --check
```

This slice still does not complete workflow execution or auth replay. It makes the new H8 records visible to live sessions and makes cached capability catalogs accountable to H8 drift memory.
