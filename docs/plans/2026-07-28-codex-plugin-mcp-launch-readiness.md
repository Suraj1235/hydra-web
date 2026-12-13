# Hydra Codex Plugin, MCP, and Launch Readiness Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Ship a verified universal Codex/Claude plugin, hardened Hydra MCP runtime, secure human web handoff, and repaired launch path suitable for public developer testing.

**Architecture:** Keep the Kernel and canonical capability IR as the only lifecycle and tool authorities. Add transport-focused plugin/MCP contracts, a loopback-only preview module whose input is actuated through H5, and small adapters for discovery, content, persistence, and release verification. Every new route degrades to the existing structured-first runtime and records a verifier-backed reason.

**Tech Stack:** Python 3.11-3.13, Pydantic/JSON Schema, MCP 2025-11-25 plus negotiated legacy versions, MCP Apps UI resources, Playwright/Patchright/Camoufox, httpx/websockets, pytest/pytest-asyncio/Hypothesis, Ruff, Mypy, setuptools, GitHub Actions trusted publishing.

---

### Task 1: Freeze the Baseline and Repair Patchright Startup

**Files:**
- Modify: `hydra_aci/enclave.py:1089`
- Modify: `tests/test_launch_path_bounded.py:132`

**Steps:**
1. Preserve the current failing regression where a hanging installed driver must time out even when Patchright is unavailable.
2. Add a second test proving a missing optional Patchright package degrades through the caller's existing Chromium fallback rather than escaping as an unexpected launch failure.
3. Move optional-package resolution outside the bounded driver-stop/start unit or inject the driver factory so the timeout test exercises only the unit named by the test.
4. Run `python -m pytest tests/test_launch_path_bounded.py -q`; expect all tests to pass.
5. Run Ruff and Mypy over `hydra_aci/enclave.py`.
6. Commit as `fix(browser): make optional Patchright startup bounded and degradable`.

### Task 2: Create the Universal Codex/Claude Plugin

**Files:**
- Create: `claude-plugin/.codex-plugin/plugin.json`
- Modify: `claude-plugin/.claude-plugin/plugin.json`
- Modify: `claude-plugin/.mcp.json`
- Create: `claude-plugin/launcher.py`
- Create: `.agents/plugins/marketplace.json`
- Modify: `claude-plugin/skills/hydra-operator/SKILL.md`
- Modify: `claude-plugin/README.md`
- Create: `tests/test_codex_plugin.py`
- Modify: `tests/test_claude_plugin.py`

**Steps:**
1. Write manifest tests requiring both host manifests to share name, version, description, skill root, MCP config, AGPL identity, repository, and install metadata.
2. Write launcher tests for: installed console script, importable `hydra_aci`, missing Python/package diagnostics, no shell interpolation, and no secret-bearing environment output.
3. Write marketplace tests that resolve the plugin path from the marketplace root and reject paths escaping the repository.
4. Add `.codex-plugin/plugin.json` with `skills`, `mcpServers`, interface metadata, icons, and accurate starter prompts.
5. Keep the existing directory as the cross-host bundle to avoid breaking Claude Code installs.
6. Change `.mcp.json` to launch a relative deterministic Python launcher from plugin root. The launcher must prefer the active interpreter and execute `hydra_aci.mcp_server` without recursively spawning itself.
7. Update the operator skill around `hydra_run`, mount/inspect/call/refresh, pending-human handoff, and exact verifier evidence.
8. Run `python -m pytest tests/test_codex_plugin.py tests/test_claude_plugin.py tests/test_packaging.py -q`.
9. Commit as `feat(plugin): package Hydra for Codex Desktop and Claude Code`.

### Task 3: Make MCP Bootstrap Tools Fully Typed and Honest

**Files:**
- Create: `hydra_aci/mcp_contracts.py`
- Modify: `hydra_aci/mcp_engine.py:186`
- Modify: `hydra_aci/adapters/mcp.py`
- Modify: `tests/test_mcp_bootstrap_tools.py`
- Modify: `tests/test_mcp_conformance.py`

**Steps:**
1. Add failing contract tests requiring every bootstrap tool to have title, input schema, output schema, and MCP annotations.
2. Encode `readOnlyHint`, `destructiveHint`, `idempotentHint`, and `openWorldHint` from canonical side-effect and route metadata.
3. Replace the stale `hydra_run` target description with the implemented optional-target contract.
4. Normalize success, failure, and `pending_human` into `structuredContent` while retaining text content for older clients.
5. Keep catalog entries compact and stable; verify equivalent refreshes do not emit `tools/list_changed`.
6. Run MCP bootstrap, pagination, conformance, stdio, and HTTP tests.
7. Commit as `feat(mcp): publish typed bootstrap contracts and annotations`.

### Task 4: Add the Secure Preview Lease Core

**Files:**
- Create: `hydra_aci/preview/__init__.py`
- Create: `hydra_aci/preview/contracts.py`
- Create: `hydra_aci/preview/leases.py`
- Create: `hydra_aci/preview/server.py`
- Create: `hydra_aci/preview/ui.py`
- Create: `tests/preview/test_leases.py`
- Create: `tests/preview/test_server_security.py`

**Steps:**
1. Define immutable `PreviewLease`, `PreviewFrame`, and `PreviewInputEvent` contracts. Lease IDs and bearer tokens must be independent random values.
2. Write tests for expiry, one-session binding, constant-time token verification, one-time completion, cancellation, and teardown.
3. Implement a loopback-only HTTP/WebSocket service. Reject non-loopback bind addresses, invalid Host/Origin, missing tokens, oversized messages, and cross-session event IDs.
4. Return `Cache-Control: no-store`, strict CSP, `X-Frame-Options`, `Referrer-Policy`, and bounded in-memory frames.
5. Build a zero-build HTML canvas component using the MCP Apps `ui/*` bridge when present and a direct loopback channel for sensitive input.
6. Ensure logs contain lease state and counts only, never URLs, frame bytes, typed values, cookies, or tokens.
7. Run preview security tests plus the security redaction suite.
8. Commit as `feat(preview): add loopback-only human handoff leases`.

### Task 5: Route Preview Interaction Through H5 and the Kernel

**Files:**
- Modify: `hydra_aci/heads/head5_camouflage.py`
- Modify: `hydra_aci/runtime/fsm.py`
- Modify: `hydra_aci/runtime/orchestrator.py`
- Modify: `hydra_aci/runtime/run_contract.py`
- Modify: `hydra_aci/sdk.py`
- Create: `tests/preview/test_h5_actuation.py`
- Create: `tests/preview/test_run_handoff.py`

**Steps:**
1. Write tests proving preview pointer, keyboard, scroll, and viewport operations can mutate a page only through new locator/coordinate-aware H5 methods.
2. Add explicit FSM events for preview opened, user active, completed, expired, and cancelled without creating a second lifecycle.
3. Capture frames on the browser's owning event loop with bounded cadence and backpressure.
4. Pause consequential runs before finalization and return a scoped `resume_id` plus preview metadata.
5. Resume only after a valid preview terminal state or explicit cancellation; re-run the consequential verifier after a user finalizes.
6. Ensure H6 and page storage state are never serialized into preview state.
7. Run preview, FSM, run-contract, and orchestration tests.
8. Commit as `feat(runtime): integrate secure preview with H5 and run lifecycle`.

### Task 6: Expose Preview Through MCP Apps with Fallback Links

**Files:**
- Modify: `hydra_aci/mcp_engine.py`
- Modify: `hydra_aci/mcp_server.py`
- Modify: `hydra_aci/mcp_http_server.py`
- Create: `tests/test_mcp_preview.py`

**Steps:**
1. Add `hydra_open_preview`, `hydra_preview_status`, and `hydra_close_preview` with typed contracts and non-destructive annotations.
2. Register `ui://hydra/session-preview.html` as `text/html;profile=mcp-app` and attach it only to the render/open tool through `_meta.ui.resourceUri`.
3. Include `structuredContent` and a short-lived loopback `resource_link` fallback for clients without MCP Apps.
4. Feature-detect the MCP Apps bridge in the component; never branch on Codex or Claude product names.
5. Test tools/list, resources/list/read, stdio ordering, SSE streaming, cancellation, redaction, and catalog revision behavior.
6. Commit as `feat(mcp): add portable live-session preview resource`.

### Task 7: Make Doctor Verify the Process Users Actually Configured

**Files:**
- Modify: `hydra_aci/harness.py:577`
- Modify: `hydra_aci/connect.py:241`
- Modify: `tests/cli/test_doctor.py`
- Modify: `tests/test_harness_conformance.py`

**Steps:**
1. Add a regression fixture containing the current stale `python -m hydra.mcp_server` Codex config and assert readiness is false.
2. Parse the effective configured command, spawn it with a bounded MCP initialize/ping/tools-list handshake, and distinguish configured, launchable, protocol-ready, and session-ready.
3. Redact environment values and bound stdout/stderr capture.
4. Make installer repair the stale module atomically while preserving unrelated TOML and plugin settings.
5. Report `ready_for_harness_use=true` only after a successful configured-process handshake.
6. Verify user and project Codex configs plus the bundled plugin launcher.
7. Commit as `fix(connect): verify effective Codex MCP process readiness`.

### Task 8: Broaden Keyless Goal-Only Destination Discovery

**Files:**
- Modify: `hydra_aci/runtime/search_backends.py`
- Modify: `hydra_aci/runtime/target_resolver.py`
- Modify: `hydra_aci/config.py`
- Modify: `tests/runtime/test_search_backends.py`
- Modify: `tests/runtime/test_target_resolver.py`
- Create: `tests/live/test_goal_only_discovery.py`

**Steps:**
1. Add fixtures for malformed results, redirects, tracker URLs, duplicates, backend timeouts, and poisoned result snippets.
2. Implement at least two bounded keyless public-search adapters over ordinary public surfaces using `FetchLadder`, egress policy, rate limiting, and strict URL normalization.
3. Treat snippets only as candidate metadata. Fetch and verify the selected destination before answering.
4. Rank trusted structured surfaces, official domains, H8 history, and MCP apps above generic search results.
5. Add a final browser-search probe only when browser use is authorized and all browserless discovery backends fail.
6. Live-test C4 and C5 plus unrelated unseen goals with no SearXNG or user search key.
7. Commit as `feat(discovery): resolve arbitrary goals without search API setup`.

### Task 9: Enforce H5 Ownership in Local Challenge Solving

**Files:**
- Modify: `hydra_aci/challenges/local/local_solver.py`
- Modify: `hydra_aci/heads/head5_camouflage.py`
- Modify: `hydra_aci/runtime/action_executor.py`
- Modify: `tests/challenges/test_local_solver_hcaptcha.py`
- Create: `tests/security/test_h5_browser_ownership.py`

**Steps:**
1. Add an AST/behavioral test rejecting direct `.click()`, `.fill()`, `.press()`, and equivalent page mutations outside H5-approved modules.
2. Extend H5 with frame-locator and existing-element actuation while keeping pacing, telemetry, and verifier hooks.
3. Replace direct reCAPTCHA, hCaptcha, and form-submit mutations with H5 calls.
4. Keep typed outcomes `solved`, `attempted_not_verified`, `human_required`, and `unsupported`.
5. Verify provider tokens remain H6 handles and one-shot challenge leases purge on every terminal path.
6. Commit as `fix(challenges): enforce H5 ownership for every browser mutation`.

### Task 10: Activate Optional Content, Document, and OCR Backends

**Files:**
- Modify: `hydra_aci/data/content_backends.py`
- Modify: `hydra_aci/data/document_pipeline.py`
- Modify: `hydra_aci/runtime/upstreams.py`
- Modify: `hydra_aci/assets/upstreams.lock.json`
- Modify: `tests/data/test_content_backends.py`
- Modify: `tests/data/test_document_pipeline.py`
- Create: `tests/data/test_optional_upstreams.py`

**Steps:**
1. Add fake-module contract tests for Trafilatura, Scrapling, Crawl4AI, Docling, and PaddleOCR so CI does not need heavyweight packages.
2. Replace inert selections with lazy adapters that normalize text, metadata, provenance, confidence, and failure reasons.
3. Put every adapter behind time/size limits and fall back to builtin extraction on import, parse, or timeout failure.
4. Replace all-zero placeholder assets with explicit unavailable/custom-asset states or validated real descriptors; never download an unverifiable model.
5. Run one optional-integration smoke for each backend available in the development environment.
6. Commit as `feat(data): activate bounded optional extraction and document workers`.

### Task 11: Wire Durable RunStore into the Runtime

**Files:**
- Modify: `hydra_aci/runtime/run_store.py`
- Modify: `hydra_aci/runtime/orchestrator.py`
- Modify: `hydra_aci/sdk.py`
- Modify: `hydra_aci/mcp_engine.py`
- Modify: `tests/runtime/test_run_store.py`
- Create: `tests/runtime/test_durable_run_resume.py`

**Steps:**
1. Write restart tests covering created, running, pending-human, resumed, completed, failed, cancelled, stale, and corrupted records.
2. Journal creation before the first route, each verified step, pause metadata, terminal state, and redaction-safe failure reason.
3. Restore only state whose capability IDs, fingerprints, verifier evidence, tenant, and expiry still match.
4. Expose redaction-safe durable status through session inspection and reject cross-tenant resume IDs.
5. Guarantee write failures degrade to in-memory execution with an explicit persistence warning rather than aborting the web task.
6. Commit as `feat(runtime): persist and safely resume Hydra runs`.

### Task 12: Reconcile Defaults, Documentation, and Claims

**Files:**
- Modify: `hydra_aci/config.py:310`
- Modify: `README.md:43`
- Modify: `docs/integrations/codex.md`
- Modify: `docs/integrations/claude-code.md`
- Modify: `docs/compatibility.md`
- Modify: `benchmarks/claims.json`
- Modify: `tests/test_robots_default_off.py`
- Modify: `tests/release/test_claims_are_backed.py`

**Steps:**
1. Choose one robots default and make config, tests, CLI help, README, and architecture docs agree. Preserve an explicit override.
2. Document plugin-first Codex Desktop installation and MCP-only fallback accurately.
3. Describe secure preview availability and client fallback without claiming all hosts render MCP Apps.
4. Remove stale task-number language and unsupported CAPTCHA/content claims.
5. Update claims only from new evidence artifacts.
6. Commit as `docs: reconcile Hydra launch behavior and evidence`.

### Task 13: Build and Verify Public Distribution Artifacts

**Files:**
- Modify: `pyproject.toml`
- Modify: `scripts/verify_release_artifact.py`
- Modify: `.github/workflows/release.yml`
- Modify: `tests/release/test_wheel_install.py`
- Modify: `tests/release/test_console_scripts.py`
- Create: `tests/release/test_plugin_artifact.py`

**Steps:**
1. Build wheel and sdist from a clean checkout and run `twine check`.
2. Install each artifact into isolated Python environments without the source tree on `PYTHONPATH`.
3. Verify import, every console script, MCP initialize/tools-list, plugin launcher, data directory isolation, and basic source-free run behavior.
4. Add the universal plugin bundle as a signed release artifact or ensure its marketplace source resolves to the release tree.
5. Keep PyPI upload behind verified trusted publishing; do not claim publication until `pip index versions hydra-aci` observes the release.
6. Commit as `build: gate Hydra release on installed-artifact and plugin smoke`.

### Task 14: Run Complete Static, Unit, Integration, and Live Gates

**Files:**
- Modify: `benchmarks/realsite_board.py` only for verifier defects proven by tests
- Create: `benchmarks/results/<commit>/...`
- Modify: `benchmarks/results/latest.json` only after a completed valid run

**Steps:**
1. Run Ruff, Mypy, and the complete pytest suite.
2. Run MCP stdio/HTTP conformance from the built wheel and plugin launcher.
3. Install the local marketplace plugin and verify Codex Desktop recognizes its manifest/MCP resource. Record any host-restart gate honestly.
4. Run C1-C25 with fresh nonces, independent verifiers, bounded retries, and the supplied LLM endpoint. Never print or persist the credential.
5. Record explicit environment skips for C17c without an owned sandbox and C22 without a vision-capable model.
6. Re-run each failure after diagnosis; fix only product defects, never weaken verifiers.
7. Store commit SHA, config, route, verifier evidence, duration, and failure reason in the result package.
8. Run a tracked-tree secret/private-plan/GTM scan before staging.

### Task 15: Review, Merge, Publish, and Push

**Files:**
- Review all changed files and generated evidence.

**Steps:**
1. Invoke `requesting-code-review` and resolve all correctness/security findings.
2. Invoke `verification-before-completion` and repeat final commands from a clean state.
3. Merge the feature branch into local `main` without rewriting unrelated newer commits.
4. Push the exact verified `main` commit to private `origin` and confirm `git ls-remote origin refs/heads/main` matches.
5. Trigger/tag the PyPI release only if trusted-publisher configuration is available and every release gate is green.
6. Verify PyPI independently before changing installation language.
7. Synchronize the public repository only from an allowlisted release tree that excludes `plan.md`, `HYDRA_MASTER_FIX_PLAN.md`, GTM files, credentials, local databases, scratch output, and private context.
8. Confirm both remote hashes and report any externally gated release step precisely.
