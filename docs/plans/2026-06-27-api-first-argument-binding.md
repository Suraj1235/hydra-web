# API-First Argument Binding Implementation Plan

> **For Codex:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Let Hydra satisfy more API-first tasks without launching a browser by binding simple natural-language goal values into required API/MCP tool arguments.

**Architecture:** Keep the first implementation deterministic and local to `HydraSDK`: select the best direct API/MCP tool, extract obvious argument values from the goal using schema-aware heuristics, validate required fields, then execute the tool with bound args. If required args cannot be bound, fall back to the browser path instead of guessing.

**Tech Stack:** Python stdlib regex/string parsing, existing JSON Schema-like tool descriptors, existing `ActionExecutor`.

---

## Design Choice

Recommended approach: deterministic schema-aware binding before API-first execution.

- It immediately fixes the current parameterless-only API-first behavior.
- It avoids adding an LLM dependency to the core SDK path.
- It preserves safety by falling back when required fields are missing or ambiguous.

Rejected alternatives:

- Full LLM tool-call planner in this slice: more powerful, but it changes runtime dependencies and needs a broader policy interface.
- Execute with empty/default args and hope API accepts it: preserves the existing failure mode and does not move Hydra toward CLI-like operation.

## Task 1: Regression Tests

**Files:**
- Modify: `tests/test_sdk.py`

**Step 1: Write the failing tests**

Add tests for:

- API-first binds a required string query argument from a quoted goal, e.g. `search for "laptop stand"` -> `{"query": "laptop stand"}`.
- API-first binds a required integer path argument from a goal, e.g. `get order 12345` -> `{"order_id": 12345}`.
- API-first falls back when a required argument cannot be bound.

**Step 2: Run test to verify it fails**

Run:

```bash
python -m pytest tests/test_sdk.py::test_api_first_binds_required_string_argument_from_goal tests/test_sdk.py::test_api_first_binds_required_integer_path_argument_from_goal tests/test_sdk.py::test_api_first_falls_back_when_required_arguments_are_missing -q
```

Expected: failures showing the executor was called with `{}` or API-first did not reject missing required args.

## Task 2: Minimal Binder

**Files:**
- Modify: `hydra_aci/sdk.py`

**Step 1: Implement helper methods**

Add private helpers on `HydraSDK`:

- `_bind_api_first_arguments(tool, goal) -> Optional[Dict[str, Any]]`
- `_coerce_bound_value(value, schema) -> Any`

Rules:

- Read `tool["parameters"]["properties"]` and `required`.
- For required string fields, prefer quoted text in the goal.
- For search/query/q fields, use quoted text or trailing text after words like `search for`, `find`, `lookup`, `query`.
- For string identifier fields such as SKU, prefer quoted alphanumeric values.
- For numeric id-like fields, bind the first integer-like token from the goal and coerce according to schema type.
- For integer/number fields, coerce numeric tokens.
- Return `None` if any required field cannot be bound.
- Include no optional fields in the first implementation unless confidently extracted.

**Step 2: Integrate with `_try_api_first`**

Replace the hard-coded `{}` executor args with:

```python
bound_args = self._bind_api_first_arguments(tool, goal)
if bound_args is None:
    await self.kernel.delete_session(session_id)
    return None
result = await self.executor.execute(None, tool.get("meta", {}), bound_args, session_id)
```

Record `bound_args` in the trace.

## Task 3: Docs

**Files:**
- Modify: `README.md`
- Modify: `docs/architecture.md`
- Modify: `docs/integrations/README.md`

Update API-first wording to say Hydra can bind simple required arguments from the goal for discovered API/MCP tools, and falls back to browser compilation when required arguments cannot be resolved.

## Task 4: Verification

Run targeted tests:

```bash
python -m pytest tests/test_sdk.py tests/test_sdk_hardening.py tests/test_executor_hardening.py -q
```

Run full suite:

```bash
python -m pytest -q
```

Expected: all tests pass. Existing unrelated async mock warnings may remain.
