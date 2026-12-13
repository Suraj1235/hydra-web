# S7-G Redaction Audit CLI Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add `python -m hydra_aci.audit.redaction` so Hydra can scan logs, traces, archive DBs, and capability catalogs for canary-secret leaks.

**Architecture:** The audit tool is a dependency-free diagnostics module, not a Head. It scans explicit files/directories as bounded text artifacts and scans SQLite text columns when `--archive-db` is supplied. Reports must never echo the canary itself; they include a canary hash, issue locations, and counts.

**Tech Stack:** Python stdlib (`argparse`, `hashlib`, `json`, `pathlib`, `sqlite3`), pytest.

---

### Task 1: Redaction Audit API

**Files:**
- Create: `hydra_aci/audit/__init__.py`
- Create: `hydra_aci/audit/redaction.py`
- Test: `tests/test_redaction_audit.py`

**Step 1: Write failing tests**

Add tests for:
- clean text file returns `ok=True`
- leaking text file returns `ok=False`, one issue, and the canary does not appear in the report JSON
- SQLite archive DB leak in `execution_traces.action_sequence_json` is reported by table/column

**Step 2: Run tests to verify failure**

Run: `python -m pytest tests\test_redaction_audit.py -q`
Expected: import failure for `hydra_aci.audit.redaction`.

**Step 3: Implement minimal API**

Add `audit_redaction(paths, canary, archive_dbs=None)` returning a JSON-safe dict with `ok`, `canary_sha256`, `scanned_files`, `scanned_databases`, and `issues`.

### Task 2: CLI

**Files:**
- Modify: `hydra_aci/audit/redaction.py`
- Test: `tests/test_redaction_audit.py`

**Step 1: Write failing test**

Use `subprocess.run([sys.executable, "-m", "hydra_aci.audit.redaction", "--canary", canary, "--json", path])`; assert exit code `1` when canary is present, output JSON has issue metadata, and neither stdout nor stderr contains the canary.

**Step 2: Implement CLI**

Add `main(argv=None)` with args: positional paths, `--archive-db`, `--canary`, and `--json`. Exit `0` for clean, `1` for leaks or scan errors, `2` for argument errors. Print text by default and JSON when requested.

### Task 3: Docs And Verification

Update `docs/api.md`, `docs/architecture.md`, and `docs/benchmarks/methodology.md` with the audit command and its role in S7-G. Run:

```bash
python -m pytest tests\test_redaction_audit.py -q
python -m py_compile hydra\audit\redaction.py
python -m pytest tests\ -q
git diff --check
```

Commit with: `feat(cohesion): add redaction audit cli [§7-G]`.
