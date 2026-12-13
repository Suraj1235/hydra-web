# S7-G Cohesion Coverage And FSM Sync Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Start Hydra S7-G cohesion hardening with verifier coverage introspection and an auto-generated Kernel FSM diagram.

**Architecture:** Keep this slice diagnostic and deterministic. `TraceVerifier.coverage()` reports which capability sources, heads, and operations are replay-covered by the built-in deterministic verifier. `hydra_aci.kernel.fsm_mermaid()` renders `VALID_TRANSITIONS` into Mermaid so docs and tests can prove the public architecture diagram matches the live FSM.

**Tech Stack:** Python stdlib only, pytest, existing `hydra_aci.verifier`, existing `hydra_aci.kernel`, Markdown docs.

---

### Task 1: Verifier Coverage

**Files:**
- Modify: `hydra_aci/verifier.py`
- Test: `tests/test_trace_verifier.py`

**Step 1: Write the failing test**

Add `test_verifier_coverage_reports_supported_sources_heads_and_operations()` asserting `TraceVerifier().coverage()` returns a dict with coverage ratio at least `0.9`, covered operations including API, MCP, static data, extraction, screenshots/PDFs, and browser postcondition evidence, plus uncovered operations including pure browser action loops.

**Step 2: Run test to verify it fails**

Run: `python -m pytest tests\test_trace_verifier.py::test_verifier_coverage_reports_supported_sources_heads_and_operations -q`
Expected: `AttributeError: 'TraceVerifier' object has no attribute 'coverage'`.

**Step 3: Implement minimal code**

Add deterministic class-level coverage metadata to `TraceVerifier` and a public `coverage()` method with a docstring. Return JSON-safe primitives only: `coverage_ratio`, `covered_sources`, `covered_heads`, `covered_operations`, `uncovered_operations`, `target_ratio`, and `meets_target`.

**Step 4: Verify**

Run: `python -m pytest tests\test_trace_verifier.py -q`.

### Task 2: Kernel FSM Diagram Sync

**Files:**
- Modify: `hydra_aci/kernel.py`
- Modify: `docs/architecture.md`
- Test: `tests/test_kernel_fsm.py`

**Step 1: Write the failing test**

Add `test_kernel_fsm_diagram_matches_code()` asserting `fsm_mermaid()` renders every `VALID_TRANSITIONS` edge and that the Mermaid block embedded in `docs/architecture.md` matches it.

**Step 2: Run test to verify it fails**

Run: `python -m pytest tests\test_kernel_fsm.py::test_kernel_fsm_diagram_matches_code -q`
Expected: import failure or missing matching block.

**Step 3: Implement minimal code**

Add `fsm_mermaid()` plus `FSM_MERMAID_DOC_START` / `FSM_MERMAID_DOC_END` constants to `hydra_aci/kernel.py`, sorted deterministically. Add a marked generated block to `docs/architecture.md`.

**Step 4: Verify**

Run: `python -m pytest tests\test_kernel_fsm.py tests\test_trace_verifier.py -q`.

### Task 3: Slice Verification

Run:

```bash
python -m py_compile hydra\verifier.py hydra\kernel.py
python -m pytest tests\test_trace_verifier.py tests\test_kernel_fsm.py -q
python -m pytest tests\ -q
git diff --check
```

Commit with: `feat(cohesion): add verifier coverage and fsm diagram sync [§7-G]`.
