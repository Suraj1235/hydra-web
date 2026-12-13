# H1/H2 Direct Capability IR Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Move H1 and H2 from raw discovery/page shapes toward native canonical Web Capability IR emission so SDK/MCP become transport and merge layers instead of semantic inference layers.

**Architecture:** H1 will compile its existing `fallback_tools`, app-data sources, sitemap URLs, and discovery evidence through the canonical IR helper with H1-specific source metadata. H2 will compile selected accessibility nodes into canonical navigation/form/download capability records without executing browser actions. SDK merging remains backward-compatible by using head-emitted catalogs when present and falling back to the current H4 descriptor conversion path.

**Tech Stack:** Python stdlib, existing `hydra_aci.capabilities` IR helpers, H1/H2 current data structures, pytest.

---

## Design Note

This slice implements the first safe layer of §7-A without changing public SDK names or browser behavior. The priority is to make H1 and H2 able to emit canonical capability IR directly while preserving the existing H4 compile-stage catalog path. H1 already produces rich tool descriptors for OpenAPI, GraphQL, MCP, `llms.txt`, embedded app data, JSON-LD, and sitemap evidence; the initial implementation should expose `ProtocolScout.compile_capabilities(discovery_result, namespace)` as a redaction-safe wrapper over those existing descriptors plus lightweight sitemap capabilities. H2 already preserves roles, names, refs, and URL/href values in the simplified AXTree; the initial implementation should expose `AXTreeCompiler.compile_capabilities(compiled_page, namespace)` for stable links and downloadable URLs, with forms handled once form-field grouping is proven.

New source types must be ranked in `hydra_aci/capabilities.py` according to the invariant order: MCP/OpenAPI/GraphQL before embedded data, sitemap, observed XHR, H2 links/downloads, route transitions, and browser actions. The first tests will pin H1 OpenAPI/GraphQL/embedded/sitemap emission, H2 link/download emission, deterministic capability identity, and redaction of query/header/cookie/body secrets. Rollback is straightforward: SDK keeps the current `_sync_session_capabilities()` fallback path through H4 `compile_capabilities()` if H1/H2 native emission is missing or raises.

### Task 1: H1 Native Capability Emission

**Files:**
- Modify: `hydra_aci/heads/head1_scout.py`
- Test: `tests/test_head1_scout_deep.py`

**Steps:**
1. Write failing tests for OpenAPI, GraphQL, embedded app data, sitemap, deterministic identity, and redaction.
2. Run the focused tests and confirm they fail because `ProtocolScout.compile_capabilities` is missing.
3. Implement `compile_capabilities()` using existing `tools_to_capabilities()` and sitemap descriptors.
4. Run the focused tests and confirm they pass.

### Task 2: H2 Native Capability Emission

**Files:**
- Modify: `hydra_aci/heads/head2_compiler.py`
- Test: `tests/test_head2_new_features.py`

**Steps:**
1. Write failing tests for link and download capability emission from simplified AXTree nodes.
2. Run the focused tests and confirm they fail because `AXTreeCompiler.compile_capabilities` is missing.
3. Implement deterministic link/download descriptor generation and canonical conversion.
4. Run the focused tests and confirm they pass.

### Task 3: Planner And SDK Merge

**Files:**
- Modify: `hydra_aci/capabilities.py`
- Modify: `hydra_aci/sdk.py`
- Test: `tests/test_capabilities.py`
- Test: `tests/test_sdk.py`

**Steps:**
1. Write failing tests for full source priority and no-duplicate head catalog merging.
2. Extend the route priority table for the new source types.
3. Teach `_sync_session_capabilities()` to merge optional head-emitted catalogs and fall back to H4 conversion.
4. Run focused and regression tests.
