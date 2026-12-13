# Hydra Codex Plugin, MCP, and Launch-Readiness Design

**Date:** 2026-07-28  
**Status:** Approved for implementation  
**Source of truth:** private `hydra-aci-dev` repository

## Objective

Turn Hydra's working developer-alpha runtime into a dependable install-and-run
experience centered on a universal Codex/Claude plugin and a hardened MCP
surface. A developer should install Hydra, ask for a web outcome (with or
without a URL), and receive a grounded result or a precise, resumable human
handoff. The same runtime must continue to own every route, browser action,
secret, challenge, verifier, and fallback.

This change does not replace Hydra's eight-head architecture. Plugin, MCP, and
preview code are transport and presentation layers over the Kernel-owned
lifecycle.

## Non-Negotiable Invariants

1. The canonical capability IR remains the only tool model exposed by every
   discovery route.
2. The Kernel owns lifecycle state and every transition is represented in the
   FSM.
3. All browser navigation and mutation, including local challenge solving and
   human preview input, passes through H5.
4. Credentials, cookies, payment details, and MFA values pass through H6 or a
   direct user-to-browser channel and never enter model-visible tool arguments,
   logs, traces, screenshots retained on disk, or generated schemas.
5. Challenge application is not challenge success. Success requires a
   verifier-backed state transition.
6. Financial or destructive finalization pauses for explicit human control.
7. MCP tools remain useful in clients that do not render MCP Apps UI.
8. Public claims are generated only from commit-pinned evidence.

## Chosen Product Shape

Hydra ships one cross-host plugin package containing:

- `.codex-plugin/plugin.json` for Codex Desktop and the universal plugin
  directory;
- `.claude-plugin/plugin.json` for existing Claude Code compatibility;
- one shared `skills/hydra-operator/SKILL.md` doctrine;
- one `.mcp.json` that launches the same `hydra_aci.mcp_server` runtime;
- install-surface assets and a local marketplace entry for end-to-end testing;
- a deterministic launcher that diagnoses missing Python/package/browser
  prerequisites and never silently starts the wrong module.

The existing Claude plugin directory is evolved in place so current users do
not lose its path. The two manifests reference the same skill and MCP config,
preventing behavioral drift.

## MCP Surface

The real-time MCP engine remains a thin facade over `HydraSDK` and the
orchestrator. It gains:

- explicit input and output schemas for bootstrap tools;
- MCP tool annotations for read-only, destructive, idempotent, and open-world
  behavior;
- accurate goal-only `hydra_run` metadata;
- structured, redaction-safe errors and pending-human results;
- a preview render tool linked to an MCP Apps UI resource;
- compact stable catalogs and list-change notifications after mount, refresh,
  auth, navigation, drift, and resume;
- conformance tests over stdio and Streamable HTTP/SSE;
- a real configured-process handshake used by `doctor` and harness installers.

## Secure Preview and Human Handoff

### Why a streamed view

Checkout and authentication pages frequently reject iframe embedding through
`X-Frame-Options` or CSP. Hydra therefore must not frame the destination URL.
It renders the existing browser session as a live, bounded screenshot stream
and forwards user input to that same session through H5.

### Host-neutral delivery

1. A run reaches `pending_human` before a financial/destructive finalization,
   MFA step, unresolved challenge, or explicitly requested inspection.
2. The Kernel creates a short-lived preview lease bound to the run, browser
   session, origin, tenant, and one-time nonce.
3. `hydra_open_preview` returns structured handoff metadata and links an MCP
   Apps resource using `_meta.ui.resourceUri`.
4. Compatible hosts such as Codex Desktop render the component inline or
   fullscreen.
5. Hosts without MCP Apps support receive the same loopback URL as a resource
   link and can open it in the system browser.
6. The component talks directly to a loopback-only preview service. Keystrokes
   do not travel through `tools/call` and therefore do not enter the model
   transcript.
7. H5 applies pointer, keyboard, scroll, and navigation events on the runtime's
   event loop. The Kernel observes route/challenge/finalization transitions.
8. The lease closes on completion, cancellation, timeout, session teardown, or
   first successful finalization.

### Preview security

- Bind only to `127.0.0.1`/`::1`; remote binding is unsupported.
- Use an unguessable, single-session bearer nonce and constant-time checks.
- Reject unexpected `Origin`/`Host` headers and cross-session identifiers.
- Apply no-store headers, strict CSP, frame restrictions, and bounded payloads.
- Keep frames in memory only and redact diagnostic metadata.
- Never expose CDP endpoints, cookies, storage state, or page HTML.
- Rate-limit input and frame capture; drop stale events under backpressure.
- Require a direct user gesture for the final consequential action.

## Goal-Only Resolution

The resolver keeps its current trusted order (explicit target, mounted state,
H8, trusted MCP apps, built-in directory), then adds bounded keyless public
discovery. Multiple independently failing backends provide candidate URLs from
ordinary public search surfaces without requiring a user API key. Candidates
are normalized through `TargetCandidate`, egress policy, trust scoring, and
structured-first probing before one is selected. Browser search is the final
discovery fallback, not the primary retrieval route.

No search result text is accepted as the answer. It only selects candidate
destinations; Hydra must fetch and verify the selected source.

## Challenge and H5 Repair

Local solver mutations move behind locator-aware H5 actuator methods. Provider
tokens stay in H6 and solver leases remain one-shot. Hydra tries authorized
local challenge handling and stealth runtimes automatically when available,
then uses the secure preview handoff when no verified local route exists.

The product reports `solved`, `attempted_not_verified`, `human_required`, and
`unsupported` distinctly. It never claims universal keyless CAPTCHA solving.

## Data Plane

Optional content and document integrations become real lazy adapters rather
than named no-ops:

- Trafilatura for article extraction;
- Scrapling for resilient structured extraction;
- Crawl4AI for JavaScript-aware crawling when installed;
- Docling for rich document parsing;
- PaddleOCR for scanned-image text when installed.

Each adapter has availability detection, time/memory bounds, provenance,
normalized output, and builtin fallback. Placeholder model manifests are
removed or replaced with validated opt-in asset descriptors; unavailable
workers report unavailable instead of pretending to run.

## Durable Runs

`RunStore` is wired at run creation, step completion, pause, resume,
finalization, cancellation, and failure. Restart recovery reconstructs only
verifier-backed state and never persists browser secrets. MCP inspection can
read redaction-safe run status; resume IDs remain scoped and expiring.

## Maintainability

This release avoids a wholesale rewrite of the large SDK/orchestrator/action
executor. New preview, MCP contracts, discovery backends, and persistence
integration live in focused modules. Existing private-method crossings are
reduced only where tests can preserve behavior. Architectural extraction is
incremental and measured by dependency tests, not file-size targets.

## Installation and Distribution

1. Build wheel and sdist from a clean checkout.
2. Install each artifact into isolated Python 3.11-3.13 environments.
3. Verify every console entry point, MCP handshake, plugin launcher, browser
   detection, and source-free wheel execution on supported operating systems.
4. Publish `hydra-aci` through PyPI trusted publishing only after artifact
   gates pass.
5. Install the plugin from a local marketplace in Codex Desktop and run the
   real MCP lifecycle.
6. Push verified work to the private repository first.
7. Synchronize only the approved public tree, excluding plans, GTM material,
   credentials, temporary evidence, local databases, and private context.

## Verification Strategy

### Fast gates

- focused TDD tests for every defect and new contract;
- Ruff and Mypy;
- MCP protocol/conformance and plugin manifest tests;
- clean wheel install and launcher tests;
- security tests for H5 ownership, preview nonce/origin isolation, redaction,
  and teardown;
- durable restart/pause/resume tests.

### Live gates

Run the supplied C1-C25 board with fresh nonces and independent verifiers,
including C17a-d. C17c remains an explicit environment skip unless an owned
sandbox account is provisioned. C22 requires a vision-capable model. Capture
route, browser use, verifier evidence, duration, failure reason, and commit SHA
for every attempt.

Run the same MCP lifecycle through the plugin launcher: initialize, list,
goal-only run, mount, inspect, call, refresh, preview handoff, cancellation,
resume, teardown, and restart recovery. A README claim may be updated only
when its corresponding artifact is committed and reproducible.

## Completion Definition

The work is complete when a clean developer machine can install Hydra from a
published artifact, enable the plugin in Codex Desktop, issue a goal without
manual MCP editing, receive a verified result or secure human handoff, and
resume to a grounded terminal state; the test suite and live board are green
or contain explicitly justified environment-gated skips; and the private
repository contains the exact verified release commit.
