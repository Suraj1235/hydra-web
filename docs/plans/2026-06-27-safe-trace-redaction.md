# Safe Trace Redaction Implementation Plan

> **For Codex:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Prevent credentials, tokens, cookies, and secret-like API payloads from being returned in SDK traces or persisted into replay archives.

**Architecture:** Add a central SDK trace serializer that reuses Hydra's existing recursive secret redactor from structured logging. Execution still receives the original arguments and results; only trace entries crossing the SDK/API/archive boundary are sanitized. This keeps actions functional while making returned traces and Head 8 replay records safe by default.

**Tech Stack:** Python stdlib, existing `hydra_aci.structured_logging.redact_secrets`, existing `HydraSDK` and `KnowledgeArchive`.

---

## Task 1: Tests

**Files:**
- Modify: `tests/test_sdk_hardening.py`
- Modify: `tests/test_sdk.py`

**Step 1: Write failing tests**

Add tests that prove:

- A trace entry with sensitive args/result fields is redacted by a new SDK helper.
- `_try_api_first()` returns and archives redacted args/results while executor receives the original bound args.
- `run()` archives and returns redacted policy args/results.

**Step 2: Verify red**

Run:

```bash
python -m pytest tests/test_sdk_hardening.py::test_safe_trace_entry_redacts_sensitive_args_and_results tests/test_sdk.py::test_api_first_redacts_trace_and_archive_but_executes_with_real_args -q
```

Expected: failures showing raw secret values are present or the helper is missing.

## Task 2: Implementation

**Files:**
- Modify: `hydra_aci/sdk.py`

**Step 1: Add serializer helpers**

Add:

```python
from .structured_logging import redact_secrets

def _safe_trace_entry(self, entry: Dict[str, Any]) -> Dict[str, Any]:
    return redact_secrets(entry)

def _safe_trace(self, trace: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [self._safe_trace_entry(entry) for entry in trace]
```

**Step 2: Integrate SDK boundary points**

Apply the serializer to:

- API-first `trace` before `archive.log_execution()` and before return.
- `_archive_and_teardown()` before `archive.log_execution()` and before return.
- `run()` before `archive.log_execution()` and before return.

Do not sanitize arguments before `executor.execute()`.

**Step 3: Guard replay of scrubbed arguments**

If a cached replay plan contains the `[REDACTED]` sentinel in its arguments,
treat it as replay drift and fall back to live planning. This prevents Hydra
from sending placeholder secrets to a destination after safe archive redaction.

## Task 3: Docs

**Files:**
- Modify: `README.md`
- Modify: `docs/architecture.md`
- Modify: `docs/api.md`
- Modify: `docs/integrations/README.md`
- Modify: `docs/comparison.md`

Document that traces are sanitized before SDK responses and replay archives, while secrets remain available only inside Head 6/executor boundaries.

## Task 4: Verification

Run targeted tests:

```bash
python -m pytest tests/test_sdk.py tests/test_sdk_hardening.py tests/test_archive_hardening.py tests/test_logging_redaction.py -q
```

Run full suite:

```bash
python -m pytest -q
```

Expected: all tests pass. Existing unrelated async mock warnings may remain.
