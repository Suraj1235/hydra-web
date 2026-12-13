# Hydra v2 Completion Plan

---

## CORRECTING ADDENDUM — 2026-06-12

**Phase 4 (CAPTCHA auto-solve) was IMPLEMENTED, not PENDING.**

The entry for Phase 4 below is stale. As of the current HEAD, `head7_router.py` contains a full implementation of CapSolver and 2Captcha API integration (`_solve_capsolver`, `_solve_twocaptcha`, `_inject_solution`) covering reCAPTCHA, hCaptcha, and Cloudflare Turnstile challenge types. The earlier "stub" characterization no longer applies.

This capability is now **GATED behind authorized-use controls** per the 2026-06-12 production-readiness plan (issue P4-3): automated challenge solving requires `HYDRA_AUTHORIZED_USE=1` and a per-domain `HYDRA_AUTHORIZED_DOMAINS` allowlist. Calling it without those flags raises `AuthorizationError`. See [docs/plans/2026-06-12-hydra-production-readiness.md](2026-06-12-hydra-production-readiness.md) for the authoritative forward-looking plan.

---

This document tracks the final steps required to complete the v2.0 specification for Project Hydra.

## Phase 1: Critical Bug Fixes (COMPLETED BY STUDIO PRIME)
- `[x]` Session TTL `_created_at` tracking
- `[x]` API call handler implementation
- `[x]` Drift wiring in SDK cache fast-path
- `[x]` Secret logging mitigation (Vault uses Camouflage with `is_secret=True`)
- `[x]` Vector Store indexing on cache
- `[x]` Playwright browser path fallback configuration

## Phase 2: Architectural Enhancements (COMPLETED BY STUDIO PRIME - Iteration 3)
- `[x]` **LaVague-Inspired DOM RAG**: Implemented `chunk_markdown` and `rag_query` in Archive, exposed as `sdk.dom_rag_query`.
- `[x]` **Skyvern-Inspired Visual Bounding Boxes**: Exposed `JS_VISUAL_MARK` logic and implemented `_id_click` in `ActionExecutor` to bypass CSS selectors, exposed as `sdk.annotate_and_screenshot`.

## Phase 3: LangChain Dynamic Tool Export (PENDING)
- `[ ]` **Refactor LangChain Adapter**: Transition from a single generic tool to dynamically generating proper LangChain tools per-page via the schema engine.

## Phase 4: Captcha Auto-Solve Stub (PENDING)
- `[ ]` **Head 7 (Router)**: Implement the actual CapSolver/TwoCaptcha API calls to replace the current stub implementation for `auto_solve`.
