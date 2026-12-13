# Harness Auto-Connect Implementation Plan

> **For Codex:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add a zero-dependency broker that installs and validates Hydra as a local MCP server for agent harnesses without manual config editing.

**Architecture:** Introduce a small `hydra_aci.harness` module that owns MCP server specs, harness config rendering, idempotent upserts, install plans, and doctor checks. Expose it through a `hydra-connect` console script so users and agents can run `hydra-connect install codex` or `hydra-connect doctor` from any environment.

**Tech Stack:** Python stdlib only (`argparse`, `json`, `dataclasses`, `pathlib`, `sys`, `importlib.util`, `shutil`). TOML support is implemented as a narrow idempotent text upsert for Codex's `[mcp_servers.<name>]` block to preserve Python 3.9 compatibility without adding dependencies.

---

### Task 1: Test the Harness Broker API

**Files:**
- Create: `tests/test_harness_broker.py`
- Create: `hydra_aci/harness.py`

**Step 1: Write failing tests**

Cover:
- MCP server spec defaults to the current Python executable and `["-m", "hydra_aci.mcp_server"]`.
- `authorize=True` adds `--authorize`.
- `build_install_plan("codex", config_path=tmp)` renders a Codex TOML block.
- `install_harness("codex", ...)` writes the block idempotently.
- `install_harness("claude-code", ...)` writes `.mcp.json`-style JSON under `mcpServers.hydra`.
- `doctor()` reports importability for `hydra_aci.mcp_server`.

**Step 2: Verify RED**

Run:

```bash
python -m pytest tests/test_harness_broker.py -q
```

Expected: import failure for `hydra_aci.harness`.

**Step 3: Implement minimal broker**

Add:
- `MCPServerSpec`
- `InstallPlan`
- `build_mcp_server_spec`
- `build_install_plan`
- `install_harness`
- `doctor`

**Step 4: Verify GREEN**

Run:

```bash
python -m pytest tests/test_harness_broker.py -q
```

Expected: all tests pass.

### Task 2: Add CLI and Packaging

**Files:**
- Create: `hydra_aci/connect.py`
- Modify: `pyproject.toml`
- Modify: `tests/test_packaging.py`
- Create or extend: `tests/test_harness_broker.py`

**Step 1: Write failing tests**

Cover:
- `[project.scripts]` includes `hydra-connect = "hydra_aci.connect:main"`.
- CLI dry-run install prints an install plan and does not write a file.
- CLI doctor exits with code 0 when core checks pass.

**Step 2: Verify RED**

Run:

```bash
python -m pytest tests/test_harness_broker.py tests/test_packaging.py -q
```

Expected: missing script/CLI assertions fail.

**Step 3: Implement CLI**

Add `argparse` commands:
- `hydra-connect doctor --json`
- `hydra-connect detect --json`
- `hydra-connect verify <harness> --config PATH --name hydra --timeout 5 --execute-smoke --json`, with `remediation` guidance in JSON and text output when a check fails.
- `hydra-connect install <harness> --config PATH --name hydra --python PATH --command CMD --arg=VALUE --authorize --backup --dry-run`

**Step 4: Verify GREEN**

Run:

```bash
python -m pytest tests/test_harness_broker.py tests/test_packaging.py -q
```

Expected: all targeted tests pass.

### Task 3: Document the Auto-Connect Path

**Files:**
- Create: `docs/integrations/auto-connect.md`
- Modify: `docs/integrations/README.md`
- Modify: `README.md`

**Step 1: Update docs**

Explain:
- Hydra's project vision: agent-computer interface for the non-MCP internet, with API/MCP-first routing when available.
- `hydra-connect doctor`
- `hydra-connect install codex`
- `hydra-connect install claude-code`
- `hydra-connect install gemini-cli`
- `hydra-connect install opencode`
- dry-run and authorization behavior.
- Current boundaries: OpenClaw auto-connect discovers a single existing agent config, creates a `hydra` agent config when none exists, and asks for `--config` when multiple agent configs exist. Existing JSON5 files with comments/trailing commas are accepted for the supported subset and rewritten as strict JSON.

**Step 2: Verify docs links**

Run:

```bash
rg -n "hydra-connect|auto-connect|Project Vision" README.md docs/integrations docs/plans/2026-06-27-harness-auto-connect.md
```

Expected: new command and vision language appear in README and docs.

### Task 4: Full Verification

**Files:**
- All touched files

**Step 1: Run targeted tests**

```bash
python -m pytest tests/test_harness_broker.py tests/test_packaging.py -q
```

**Step 2: Run full suite**

```bash
python -m pytest -q
```

Expected: all existing tests remain green.
