# §7-C Completion — H8 Web Memory: Consumption, Replay, DOM-Drift

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:test-driven-development for every task below.

**Goal:** §7-C's storage layer and passive hydration are done (`docs/plans/2026-07-05-s7c-*.md`).
This slice makes the stored shape *do work* on remount: DOM-path drift detection, auth-pattern
replay without secret exposure, verified-workflow replay by stable id, and end-to-end id rotation
wired into the live SDK path (not just storage primitives).

**Scope boundary (per approved plan, `docs/plans/analyse-the-repo-and-goofy-beacon` equivalent):**
this slice does NOT build the public `hydra_aci.workflows.list/call` SDK namespace or `hydra_workflow`
MCP tool — those stay in §7-H. This slice only makes an *already-stored* verified workflow
replayable internally by stable id and preferred by the route planner.

**Architecture:** H8 (`hydra_aci/heads/head8_archive.py`) remains the storage/validation owner. New
orchestration logic is added as SDK-owned helpers (`hydra_aci/sdk.py`) and one new orchestrator module
`hydra_aci/auth_replay.py` (not a head — same pattern as `hydra_aci/probe.py`), reusing existing H5
(`BiometricCamouflage`) and H6 (`SecurityVault`) primitives rather than inventing new DOM/secret
handling. No new kernel FSM state is added — auth replay and workflow replay both execute during
the existing `DISCOVERING` phase of `mount()`/`compile()`.

**Tech stack:** Python stdlib, existing `HydraSDK`, `KnowledgeArchive`, `BiometricCamouflage`,
`SecurityVault`, canonical capability dicts, pytest, existing fake-page/fake-camouflage test
doubles (grep `tests/test_probe.py` and `tests/test_action_executor*.py` for the established
pattern before inventing new fakes).

---

### Task 1: DOM-path drift fingerprint

**Files:** Modify `hydra_aci/sdk.py` (`_capability_drift_fingerprint`, `sdk.py:2999`). Test:
`tests/test_sdk.py` or `tests/test_capabilities.py`.

**Gap (confirmed by reading `sdk.py:2999-3013`):** the fingerprint hashes `input_schema`,
`output_schema`, `source_type`, `side_effect`, `verifier`, and a rolled-up `identity` dict, but has
**no dedicated `dom_path_hash` key**. `docs/h8-web-memory.md` already (incorrectly) claims this key
exists. H2 link/route capabilities carry a `tree_path` positional breadcrumb in
`meta["identity"]["tree_path"]` (`head2_compiler.py:448`); form capabilities carry no path signal
at all (`head2_compiler.py:364-399`) — out of scope to add path-threading to forms in this task.

**Step 1 — failing test:** `test_h8_drift_fingerprint_detects_dom_path_change` — build two synthetic
H2-shaped link capability dicts identical except `meta.identity.tree_path` ("0.1" vs "0.3"). Assert
`HydraSDK._capability_drift_fingerprint(cap_a)["dom_path_hash"] != ..._fingerprint(cap_b)["dom_path_hash"]`
while `schema_hash` stays equal, AND that `archive.detect_capability_drift(domain, cap_id, fp_b)`
returns `True` after seeding `fp_a`.

**Step 2 — implement:** add `"dom_path_hash": cls._stable_json_hash(identity.get("tree_path") or identity.get("selector") or "")` to the returned dict in `_capability_drift_fingerprint`. Reuses
existing `_stable_json_hash`/`redact_secrets` — no new redaction surface.

**Step 3 — verify:** `python -m pytest tests/test_sdk.py -k drift -q` and the full drift/archive
suite green.

---

### Task 2: Capability-id stability regression test

**Files:** Test only, in `tests/test_capabilities.py`.

This documents an existing invariant rather than fixing a bug — `tool_to_capability`/
`_stable_capability_id` (`capabilities.py:126-159`) is a pure function of its inputs, so calling it
twice with byte-identical tool dicts should already produce identical ids. Write
`test_capability_id_is_stable_across_refresh_when_surface_unchanged` calling `tool_to_capability`
twice with the same input tool dict and asserting `cap1.id == cap2.id` and
`cap1.meta.get("identity") == cap2.meta.get("identity")`. If it fails, that is a real bug to fix in
`_stable_capability_id`; if it passes immediately, keep it as the regression guard — TDD's "red
first" does not require an artificial failure when the invariant is already load-bearing elsewhere.

---

### Task 3: Auth-pattern replay without secret exposure

**Files:** Create `hydra_aci/auth_replay.py`. Modify `hydra_aci/sdk.py` (call site in `_compile()`/`mount()`
after `_load_credentials_into_vault`, `sdk.py:321`, and after `_hydrate_session_h8_memory`). Test:
`tests/test_auth_replay.py`.

**Design — split into a pure matcher and a thin executor, per "reuse, don't reinvent":**

1. `match_pattern_fields_to_form(pattern: dict, compiled_form: dict, hash_fn) -> list[FieldAssignment]`
   — **pure, no I/O.** `pattern["pattern"]` holds redaction-safe descriptors written by
   `save_auth_pattern` (role, field_type, name_hash — see `head8_archive.py:636-698` for the
   allow-listed key set). `compiled_form` is H2's pre-redaction internal field list (has real field
   names, not yet hashed). For each live field, hash its name with the same `_hash_text` H2 uses and
   match against `pattern`'s stored `name_hash`. Return `[{field: <live field ref>, role: str,
   is_secret: bool}]`. Unit-test this exhaustively with plain dicts — no browser needed.
2. `replay_auth_pattern(session, archive, domain, camouflage, vault, page, credentials, session_id) -> dict`
   — thin orchestrator: `archive.get_auth_patterns(domain)` → if empty, return
   `{"attempted": False, "reason": "no_stored_pattern"}`. Otherwise run the matcher, then for each
   assignment: if `is_secret`, call `vault.inject_secret(page, selector, vault_key, camouflage=...,
   session_id=...)` (existing primitive, `head6_vault.py:952` — plaintext never leaves H6); else call
   `camouflage.human_type(element, value)` using the plaintext from `credentials` matched by role
   (never persisted anywhere). Locate the submit control the same way (`button_name_hash` match) and
   `camouflage.human_move_and_click(...)`. Return a **redaction-safe** result dict (pattern name,
   success bool, field-role list — never a raw value).

**Tests:**
- `test_match_pattern_fields_to_form_matches_by_name_hash` (pure, no fakes needed).
- `test_replay_auth_pattern_uses_vault_inject_secret_for_password_role` — fake vault/camouflage,
  assert `inject_secret` called for the password-role assignment and the raw secret value never
  appears in the returned dict, in any argument passed to `camouflage.human_type`, or in
  `session["events"]`.
- `test_replay_auth_pattern_returns_not_attempted_when_no_pattern_stored`.
- `test_auth_replay_redaction` — canary-secret test: seed vault with a canary secret, run replay,
  assert the canary string appears nowhere in the returned dict, logs, or archived trace.

**Wiring:** add `HydraSDK._maybe_replay_auth_pattern(session, domain, credentials)` called once
during `_compile()` right after credentials are loaded into the vault and H8 memory is hydrated,
gated on `credentials and session.get("h8_memory", {}).get("auth_patterns")`. Guard with
try/except recording a `auth_replay_failed` event on failure — never raise into the caller (matches
the existing `capability_compile_failed` pattern at `sdk.py:2889-2964`).

---

### Task 4: Verified-workflow replay by stable id + route-planner preference

**Files:** Modify `hydra_aci/capabilities.py` (`_route_priority`, `capabilities.py:420`), `hydra_aci/sdk.py`.
Test: `tests/test_sdk.py`, `tests/test_capabilities.py`.

**Design (per research — this is genuinely open design space, no existing partial implementation
to preserve):**

1. Add `"verified_workflow": -1` to `_route_priority`'s `source_order` map (sorts ahead of `mcp`'s
   `0`) so a matching verified workflow is always preferred when present and unblocked.
2. `HydraSDK._verified_workflow_capabilities(session, domain) -> list[dict]` — reads
   `session["h8_memory"]["verified_workflows"]` (already hydrated by `_hydrate_session_h8_memory`),
   and turns each into a pseudo-capability dict: `source_type="verified_workflow"`,
   `tool_name=f"workflow_{workflow_id}"`, `verifier` populated from the stored
   `preconditions`/`postconditions`, `meta={"workflow_id": ..., "steps": [...]}`. Feed these into
   `plan_route()` alongside the regular capability list in `_sync_session_capabilities()` so an
   exact-match workflow can win the route.
3. `HydraSDK._replay_verified_workflow(session, workflow_id, arguments) -> dict` — resolves each
   step's `capability_id` through `archive.current_capability_id(domain, capability_id)` (existing,
   tested primitive, `head8_archive.py:935`) before dispatching via the existing `call_tool()` path,
   so a workflow survives underlying capability drift/rotation. This is the "callable by stable id"
   surface — internal only, not exposed as a new public SDK method in this slice (see scope
   boundary above); `call_tool()` gains a small internal branch: if `tool_name` starts with
   `workflow_`, dispatch to `_replay_verified_workflow` instead of the JIT-tool path.

**Tests:**
- `test_verified_workflow_capability_outranks_regular_capabilities_in_route_plan`.
- `test_h8_verified_workflow_replays_by_stable_id_across_drift` — seed a workflow whose step
  references `capability_id="cap_v1"`, seed an id-map `cap_v1 → cap_v2` via
  `archive.map_capability_id`, call `call_tool(session_id, "workflow_<id>", {})`, assert the
  resolved dispatch used `cap_v2`, not the stale `cap_v1`.
- `test_replay_verified_workflow_redaction` — no secret/argument leakage into the returned trace.

---

### Task 5: End-to-end drift → id rotation

**Files:** Modify `hydra_aci/sdk.py` (`_cached_capabilities_match_h8_memory`, `sdk.py:3031`, and
`_sync_session_capabilities`, `sdk.py:3119`).

**Gap (confirmed):** `map_capability_id`/`current_capability_id` are fully tested storage
primitives (`test_capability_id_rotates_and_maps_on_drift`) but are **never called from any live
SDK path** — drift today only rejects a cache entry or flags a fingerprint stale; it never mints a
new id or registers the mapping.

**Implement:** in `_sync_session_capabilities()`, when `detect_capability_drift(...)` returns
`True` for a capability whose id is unchanged from a prior mount (i.e. same id, different
fingerprint — a true in-place drift, not a brand-new capability), call
`archive.map_capability_id(domain, old_id, new_id, reason="drift")` where `new_id` is the freshly
computed `_stable_capability_id` for the current surface. Then resolve ids at lookup time: `call_tool()`
and the capability index lookup should call `archive.current_capability_id(domain, requested_id)`
before failing a lookup, so a caller holding a stale id from a previous mount still resolves.

**Tests:**
- `test_sync_session_capabilities_rotates_id_and_maps_old_to_new_on_drift`.
- `test_call_tool_resolves_stale_capability_id_via_h8_id_map`.

---

### Task 6: Docs, redaction audit, full regression

**Files:** `docs/h8-web-memory.md` (fix the `dom_path_hash`/`response_shape_hash` doc/impl gap —
either implement `response_shape_hash` too or correct the doc to match what's actually stored),
`docs/architecture.md`, `docs/capability-compiler.md` ("What Remains" section — remove the two
items this slice closes).

**Verification (must all be green before this slice is done):**

```powershell
python -m pytest tests\test_capabilities.py tests\test_archive_replay.py tests\test_h8_memory_integration.py tests\test_auth_replay.py tests\test_sdk.py tests\test_mcp_engine.py tests\test_mcp_server.py -q
python -m pytest tests\ -q
python -m py_compile hydra\sdk.py hydra\capabilities.py hydra\auth_replay.py hydra\heads\head8_archive.py
git diff --check
```

Full suite must stay at **1535+ passed, 0 failed** (allow growth from new tests, never regression).
Every new data-touching module (`auth_replay.py`) ships a canary-secret redaction test per project
invariant (Section 3 of the master plan).

**Rollback:** every new consumption path (auth replay, workflow replay, id-rotation-on-drift) is
additive and guarded by try/except recording an event on failure, never raising into `mount()`/
`compile()`/`call_tool()`. If any of Tasks 3–5 destabilize the suite, they can be reverted
independently since each lands as its own commit.
