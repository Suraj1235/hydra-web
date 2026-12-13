# Browser-As-Probe Foundation Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add the first real browser-as-probe orchestrator so Hydra can stop after discovering a sufficient direct capability instead of defaulting to click/type loops.

**Architecture:** `hydra_aci/probe.py` is an orchestrator, not a ninth head. It composes the existing mounted session, H2/H3/H4 capability catalog, route planner, H7 challenge status, H8 trace persistence hooks, and H5-governed navigation/action paths exposed by the SDK. The first slice is intentionally small: budget accounting, stop-condition decisions, stable-navigation filtering, probe result shape, config defaults, and SDK plumbing.

**Tech Stack:** Python dataclasses, existing `HydraConfig`, canonical capability dicts from `hydra_aci/capabilities.py`, SDK session dictionaries, pytest/asyncio tests.

---

### Task 1: Probe Core Types And Stop Conditions

**Files:**
- Create: `hydra_aci/probe.py`
- Test: `tests/test_probe.py`

**Steps:**
1. Write failing tests for `ProbeBudget`, `ProbeResult`, and `probe_site()` returning immediately when a structured route is already available.
2. Add tests for time, action, and request budget exhaustion.
3. Implement dataclasses plus pure helper functions for classifying direct/browser capabilities and deciding `should_continue_browser`.
4. Verify with `python -m pytest tests\test_probe.py -q`.

### Task 2: Stable Navigation Filtering And Trace Shape

**Files:**
- Modify: `hydra_aci/probe.py`
- Test: `tests/test_probe.py`

**Steps:**
1. Write failing tests proving probe action candidates include only `html_link`, `download`, and `route_transition`; exclude arbitrary `browser_dom` buttons/forms.
2. Write failing test for redaction-safe `replay_trace_id` and trace events that do not include raw secret query values.
3. Implement bounded route map and trace summary fields.

### Task 3: SDK And Config Wiring

**Files:**
- Modify: `hydra_aci/config.py`
- Modify: `hydra_aci/sdk.py`
- Test: `tests/test_sdk.py`

**Steps:**
1. Add probe config defaults and env overrides.
2. Add `probe` mode argument to `mount()` with `"off"`, `"auto"`, and `"always"`.
3. In `sdk.probe()`, call the new orchestrator after `mount(probe="off")`, store `ProbeResult` fields in the session, then persist probe memory through existing H8 code.
4. Add tests for `mount(probe="off")` not invoking the orchestrator and `probe()` returning a `probe_result`.

### Task 4: Docs And Verification

**Files:**
- Create: `docs/browser-as-probe.md`
- Modify: `docs/architecture.md`
- Modify: `docs/api.md`
- Modify: `docs/capability-compiler.md`

**Steps:**
1. Document the probe budgets, stop conditions, and stable-navigation-only rule.
2. Run focused tests, the §5 regression sweep, `py_compile` on touched Python files, and `git diff --check`.
