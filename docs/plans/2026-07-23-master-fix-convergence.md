# HYDRA ACI — MASTER FIX PLAN (finish-line convergence)

Repo: `D:\hydra_aci` · Branch: `spine/finish-line-build` (16 unpushed commits, local-only) · HEAD `33921bb`
Authorship: Suraj Kuncham · Status date: 2026-07-23
Evidence basis: adversarial-verifier CONFIRMED/PLAUSIBLE findings only. REJECTED items (D5 placeholder `T1`) are dropped. Every fix below is anchored to a file:function and a finding id.

---

## 0. Executive read — what is actually true

Three things must be corrected on the board before anything is planned:

1. **The "red suite" is real and has a single proven root cause.** `tests/test_data_api.py::test_run_respects_max_steps` regressed at clean HEAD because the **repeated-read guard (commit `ad173bc`) is unscoped by side-effect** — it refuses the 3rd identical `(tool,args)` call for *any* tool, appends to `history` (so `steps==3`) but skips `call_tool`/`trace.extend` (so `trace==2`). Bisected: passes at `fa7c3eb`, fails at `ad173bc`+. (D1-F2, D6-F1, D7-F1, D8-F1, D8-F2). The working tree already **masks** this by varying the test's args (D8-F4) — that restores green but leaves the guard-scope correctness question open. **HARD RULE 3 requires we resolve the guard scope, not just the test.**

2. **The "C6/C13/C19/C20 all PROVEN model-limited" verdict is over-generalized.** Only **C6** has a genuine 3-driver A/B (Jul 23). C13/C19 evidence is **Jul 18, single-driver, pre-dating** the read-tool fixes. **C20 is at least partly a Hydra bug**, not a model ceiling: `evaluate_js` returns its value under `result['result']`, which **neither the verifier nor the anti-fabrication grounding guard can read** (D1-F3), so a genuinely-retrieved count can never verify. (D1-F6, contradiction #1).

3. **`read_web_page`'s "always survives the relevance filter" guarantee (`38c937c`) is silently undone** by a second, independent `tools[:20]` slice in `llm_policy._build_prompt` (D1-F1). On any mount with ≥20 relevant tools the appended 21st entry (`read_web_page`) is cut from the prompt text the model actually reads. This bites exactly the large-mount classes the model-limited verdict rests on — and it also moots the "prompt is too big" worry (D8-F8, contradiction #2).

**Realistic ceiling from THIS machine/IP with CURRENT models:** the ~14 genuine-green classes hold; C20 becomes reachable in code; C15/C17d get materially faster; C1/C3/C14 stay env-bound (rate-limit) absent a token/clean IP; C6 stays model-limited; C10/C11/C25 (heavy-SPA) and C22 (vision) are research-grade and will not close this pass. See §External Requirements.

---

## 1. WORKSTREAMS (prioritized)

### P0 — Regression net + red suite (gates everything)

> Nothing else may land until (a) the guard-scope decision is made and committed with an explicit rationale, and (b) a full, no-`-x` hermetic suite run is green and captured.

**P0.1 — Scope the repeated-read guard to read-only/query actions; reconcile the test explicitly.**
- **Problem:** The guard at `orchestrator.py` (~1716–1741) computes `call_signature` for *every* tool with no side-effect gate — unlike the mutation-replay guard two blocks above, which is gated by `_MUTATION_REPLAY_GUARD_EFFECTS` (~1666–1668). On the 3rd identical call it grows `history` but skips `call_tool`/`trace.extend`, breaking the `steps == len(trace) == await_count` invariant `test_run_respects_max_steps` encodes. (D1-F2, D8-F1, D8-F2)
- **Why it works:** Restricting the collapse to declared read/query actions (`meta.action` ∈ {`static_data_query`, `api_call`, `read_web_page`, `web_read`, `extract_*`}) preserves the guard's real purpose (stop an LLM re-issuing an identical structured/text read that cannot change) while never intercepting an unclassified or action-class tool that may legitimately be re-issued (e.g. a settle-poll on a heavy SPA). Mirrors the proven pattern the mutation-replay guard already uses.
- **How:** In `hydra_aci/runtime/orchestrator.py`, before computing `call_signature` (~1716), add a `_capability_side_effect(mounted, tool_name)`/`meta.action` gate defining a new `_REPEATED_READ_GUARD_ACTIONS` allowlist; tools not in it (or unclassifiable, e.g. a test double `dummy_tool`) never enter the guard. Keep the existing guard tests (`tests/runtime/test_goal_loop.py::test_repeated_identical_read_is_guarded_not_looped_forever`, and the uncommitted `test_static_query_variation_read_is_guarded_not_looped_forever`) green. Then, per HARD RULE 3, **restore `test_run_respects_max_steps` to its original identical-args body** (undo the D8-F4 working-tree accommodation) and confirm `steps==3 / trace==3 / await_count==3`; commit with a message that states the reconciliation explicitly. Add a docstring near `run()`'s return-shape (~1914) documenting that `steps` counts every policy turn while `trace` counts only turns that reached `call_tool`.
- **Classes:** correctness across the whole spine (all 24 route through `run()`); removes the only confirmed suite failure. No live-class answer changes.
- **Risk:** Medium. This guard is a primary loop-breaker; keep both guard-behavior tests green while narrowing. Do not weaken/delete any test.
- **Effort:** M · **Fixable from:** code.

**P0.2 — Establish a mechanical regression net + full no-`-x` gate.**
- **Problem:** The regression escaped because the "targeted subset" (`tests/runtime/`, `tests/test_data_fetch_ladder.py`) structurally cannot select `tests/test_data_api.py` (a top-level sibling). (D6-F2) And the only real full run used `-x`, stopping after the first failure and leaving ~1509 of 3211 tests unexecuted; the no-`-x` log is 0 bytes — "exactly one failure" is **unproven**. (D6-F3)
- **Why it works:** A grep-derived net keyed to the touched source file is mechanically complete (can't "forget" a consumer); a full no-`-x` run is the only way to enumerate the true failure set.
- **How:** Define a rule (document in `CLAUDE.md`/CONTRIBUTING): any diff touching `orchestrator.py`, `action_executor.py`, `sdk.py`, or `compliance.py` triggers a **full hermetic `pytest` with no `-x` and no path filters** before commit/push. Run it now over the dirty tree, capture to a fresh non-empty log, and diff the failure list against P0.1. Only after that log is green does any P1 work land.
- **Classes:** all 24 (process gate). **Risk:** none (process). **Effort:** S · **Fixable from:** mixed (code rule + env run).

---

### P1 — Highest-class-count code fixes (leverage-ordered)

**P1.1 — Unify prompt tool-truncation so `read_web_page` cannot be silently dropped.** *(CONFIRMED, D1-F1)*
- **Problem:** `planner.filter_tools_by_relevance` (planner.py ~496–511) returns up to `limit=20` then appends `read_web_page` as a 21st element; `llm_policy._build_prompt` (llm_policy.py ~427) independently re-slices `for t in tools[:20]`, cutting the appended entry whenever the ranked list already had ≥20. DOM-heavy mounts routinely compile 54–90 tools (`c15prof.log`, kayak 84), so the universal read tool is absent from the prompt text exactly when a second source / continuation is needed.
- **Why it works:** One source of truth for the cap means an invariant established once (keep `read_web_page`) survives to what the model reads. Structural, model-independent; also resolves contradiction #2 (the append neither helps nor costs when it's being dropped).
- **How:** Make `_build_prompt` consume the already-bounded list as-is (drop its own `[:20]`), OR move the "read tool must survive" guarantee into `_build_prompt` as the last render step. Add a regression test asserting the literal tool name appears in the **rendered prompt string** (not just the filtered list) — closing the gap the planner-level test leaves.
- **Classes:** C6, C13, C19, C20 + heavy-SPA C10/C11/C25 (all large-catalog mounts). **Caveat (open gap):** no one has quantified whether C6's small python.org/Wikipedia mount actually reaches ≥20 tools; if it stays under, P1.1 helps C13/C19/C20/C10/C11/C25 but not C6 specifically — verify during the re-A/B (P2.6).
- **Risk:** Low; touches only LLM-policy prompt construction, not structured/deterministic routing. **Effort:** S · **Fixable from:** code.

**P1.2 — Make `evaluate_js` results recognizable evidence.** *(CONFIRMED, D1-F3)*
- **Problem:** `_evaluate_js` returns the value under `result['result']` (action_executor.py ~2856). `verifier._evidence_for_entry` (verifier.py ~300–344) has no branch reading `result['result']` for `evaluate_js`; `orchestrator._evidence_payload_text` (orchestrator.py ~105–133) checks `content/text/markdown`, `body/json/mcp_response/response`, `extracted_data/data/matches/value` — `result` is in none. So a C20-style count via `evaluate_js` can neither verify nor survive the numeric anti-fabrication grounding guard, despite being genuinely retrieved.
- **Why it works:** Closes an evidence-recognition gap (bookkeeping), not a model gap. The value was already correctly retrieved; once recognized, a correct C20 run both verifies and passes grounding.
- **How:** (1) `verifier._evidence_for_entry`: add an `action=='evaluate_js'` branch treating a non-null/non-empty `result['result']` as evidence (`evaluate_js.result`). (2) `orchestrator._evidence_payload_text`: render `result['result']` as text when present. Guard against `undefined`/null/empty-string using the existing `_has_value`/`_non_empty_text` helpers.
- **Classes:** C20 (reclassifies it from "model-limited" to partly code-fixable); generally helps any computed-value read. **Risk:** Low, additive. **Effort:** S · **Fixable from:** code.

**P1.3 — Fix the read-loop "act or answer" nudge tool-name matcher.** *(CONFIRMED, D1-F4)*
- **Problem:** `llm_policy._READ_TOOLS = ('extract','semantic','visual_mark','read_page','query_semantic')` (llm_policy.py ~475), substring-matched against executed tool names (~477–479). None match `static_data_query`, `direct_fetch_data`, `read_web_page`, or `web_read` — the exact tools in the C6 loop — so the unstick nudge never fires for the scenario it was written for.
- **Why it works:** An existing, well-designed mechanism (3+ consecutive read-only steps → explicit "take an action / answer" instruction) simply never activates for this codebase's own read-tool names. Fixing the matcher applies it where intended.
- **How:** Replace the hardcoded substring tuple with a `meta.action`-based check (reuse the `_mounted_tool_action` vocabulary already read in `orchestrator.py`), or at minimum add the four names above.
- **Classes:** C6, C13, C19 (compounds with P1.1 — the nudge is useless until the tool is visible in the prompt). **Risk:** Very low, additive. **Effort:** S · **Fixable from:** code.

**P1.4 — Skip/shrink the domain-root scout for deep-URL, in-page-action targets.** *(CONFIRMED, D2-F1)*
- **Problem:** `orchestrator.mount()` (~358) calls `sdk._scout` unconditionally; `ProtocolScout.scout()` always collapses to the domain root under an 18s budget. `c15prof.log` line 1 confirms an 18s Wikipedia scout exhausted for a deep `?action=edit` DOM-action target that a domain-root API spec can never satisfy — ~18s of the ~64s mount is pure waste.
- **Why it works:** A domain-root spec sweep structurally cannot produce a capability for a page-specific DOM action, so its tax has zero chance of a different outcome. Skipping it removes ~18s without touching the API-first branch other classes depend on.
- **How:** Add a conservative pure-function gate `_scout_worth_attempting(target, goal)` before the `_scout` call: skip (or drastically shrink the budget) only when BOTH (a) the URL has a meaningfully deep path/query beyond `/` AND (b) the goal signals an in-page DOM action (reuse the existing goal-verb vocabulary — do not invent heuristics). Leave scout fully unconditional for bare-domain/explore mounts.
- **Classes:** C15, C17d (perf). **Risk:** Medium — scout results are cached per-domain, so a wrong skip on a domain's *first* mount forgoes structured discovery for later mounts too. Ship with tests pinning that C1/C2/C3-shaped (bare-root/explore) mounts still scout, and confirm C16 (deep-URL OSM, already green) stays neutral. **Effort:** M · **Fixable from:** code.

**P1.5 — Instrument the mount/nav/compile path and bound `page.goto`.** *(CONFIRMED accounting-gap D2-F3; refutes board's "huge prompt" cause D2-F2)*
- **Problem:** ~210s of the 305s C15 timeout is unattributed by any instrumented function; `mount()` end-to-end, `human_navigate`'s `page.goto` (no explicit timeout → silent 30s default), and `AXTreeCompiler`'s up-to-60s retry deadline are all uninstrumented/loosely bounded. Separately, the board's stated cause for the 24.8s first LLM call ("59 tools + heavy AXTree in prompt") is **refuted**: `_build_prompt` caps at 20 tools and embeds no AXTree; the second, larger-history call was 4× faster (D2-F2) — the 24.8s is provider/cold-start latency.
- **Why it works:** Converts invisible worst-case waits into observable, bounded budgets; a slow heavy page then fails fast and diagnosably instead of silently eating an external caller's timeout. Does not change correctness.
- **How:** Add phase timers/logs in `orchestrator.mount()` (scout / structured-compile / browser launch / navigation / initial AXTree compile); add an explicit `timeout=` to `page.goto` in `head5_camouflage.human_navigate` (~1178); log elapsed consumption of `ax_total_deadline_seconds` in `head2_compiler`. Optionally add a run-level wall-clock check that only skips an *upcoming optional* retry/settle phase (never aborts an in-flight step). Also add a defensive per-tool `description` length cap (~200 chars) in `_build_prompt` and bound cumulative `_LATEST_OUTPUT_SNIPPET_LIMIT` growth (D2-F2 defensive tail-latency lever).
- **Classes:** C15, C17d (diagnosability + tail latency). **Risk:** Low for instrumentation/goto bound; Medium only if a run-level short-circuit is miscalibrated. **Effort:** M · **Fixable from:** code (root latency partly provider-side/env).

**P1.6 — Ratify the two uncommitted working-tree diffs (query-collapse + full-page-return).** *(CONFIRMED sound, D8-F3)*
- **Problem/why:** (a) orchestrator collapses query-only variations of a `static_data_query` read to one repeated-read signature (so a model can't dodge the guard by nudging the query string); (b) `action_executor` returns the FULL page (≤40000 chars, with a grep fallback above threshold) for a `direct_fetch` read instead of snippets that caused re-filter loops. Both are narrowly gated (query-collapse only when `_mounted_tool_action=='static_data_query'` with a `query` arg; full-page-return only for `direct_fetch` payloads) and provably inert for `dummy_tool`/`{}` — they neither cause nor fix the max_steps regression.
- **How:** Keep as-is; they arrive with passing TDD tests. They remove first-source re-filter thrash but do **not** fix the C6 tool-switch ceiling (which P1.1 addresses). Land them in the same commit series as P0.1 so the guard-scope change and the query-collapse behavior are reconciled together.
- **Classes:** C4, C6, C7, C8 (removes read thrash; partial for C6). **Risk:** Low, confined to those code paths. **Effort:** S (already written) · **Fixable from:** code.

---

### P2 — Env / model / durability unblocks

**P2.1 — Generic per-host Authorization-header injector wired to H6 (JIT secret).** *(CONFIRMED code-correct + missing seam, D4-F2 / D7-F8)*
- **Problem:** C1/C3/C14 fail on GitHub's unauthenticated 60/hr **per-IP** quota (403 JSON body, correctly rejected by `_direct_fetch_status_ok`). The structured path is code-correct; there is **no seam** by which an operator-provided token reaches request headers — grep finds no `GITHUB_TOKEN`/Authorization-from-env on the fetch path. `RequestSigner.sign_headers`/`use_secret_async` (head6_vault.py ~162/233/1186) exist but are unwired.
- **Why it works:** Turns a 60/hr unauthenticated quota into an authenticated (e.g. 5000/hr) quota for **any** host the operator keys a token for — a generic capability, not a GitHub branch (respects HARD RULE 3). `_direct_fetch_status_ok` remains the safety net (a bad/expired token still 403s and falls through).
- **How:** Add `_host_auth_headers(sdk, host)` in `fetch_ladder.py` that asks `sdk.vault` (H6) for a per-host bearer/token secret (never logged), merged into the headers dict in `_fetch_raw_uncached`/`_from_api`. Lookup must fail silently (no header) when unconfigured so today's byte-identical behavior is preserved for every other rung/test.
- **Classes:** C1, C3, C14. **Risk:** Low if scoped to header-merging. **Dependency:** the token itself is a **USER/ENV** action (H6 JIT-only, never committed). **Effort:** M · **Fixable from:** mixed (code seam + user-provided token).

**P2.2 — Symmetric Cloudflare-interstitial robots fail-open.** *(CONFIRMED, D4-F3)*
- **Problem:** `RobotsPolicy._fetch_robots` (compliance.py ~133–205) fails open only on rate-limit signal headers; a Cloudflare 403 interstitial (`server: cloudflare`, `cf-mitigated: challenge`, "Just a moment…") on `robots.txt` is read as authoritative `Disallow:/` and cached.
- **Why it works:** Mirrors the already-proven rate-limit fail-open (symmetric header/body-signal detection, fall through, no-cache-of-non-result). **Honest caveat:** it changes the failure mode from "robots-blocked before any rung" to "robots allows, origin GET still 403s" — it does **not** flip C12, which already passes via the compliant `api.stackexchange.com` substitution in the driver.
- **How:** Extend `_looks_like_rate_limit` (or add `_looks_like_cloudflare_challenge`) to detect the Cloudflare signals in the same branch; add a TDD regression test in `tests/test_compliance.py`.
- **Classes:** C12 (robustness only; not required for the current pass). **Risk:** Low, additive fail-open. **Effort:** S · **Fixable from:** code.

**P2.3 — Reclassify F-08 as RESOLVED (documentation).** *(CONFIRMED, D4-F1)*
- **Problem/why:** `egress.py` (~30/438) attaches a real default UA to every request; `fetch_ladder._fetch_raw_uncached` (~1038–1077) retries a 403 once with an identifying UA and returns the original if the retry is also 403 — both hermetically test-covered. Residual GitHub failures are the distinct rate-limit issue (P2.1), not empty-UA.
- **How:** Update `LIVE_FAILURE_LOG.md` F-08 status OPEN→RESOLVED with anchors; no code change.
- **Classes:** C1/C3/C14 (clarifies attribution). **Risk:** none. **Effort:** S · **Fixable from:** code (doc).

**P2.4 — Wire RunStore for cross-process resume durability (additive, best-effort).** *(CONFIRMED unwired, D7-F4)*
- **Problem:** `run_store.py` is fully implemented but referenced only by its own test — zero producer call sites. `sdk.resume()` (~4467) does an in-memory `kernel.sessions.get`, so a killed/restarted process cannot resume a `pending_human` pause.
- **Why it works:** RunStore's API already maps 1:1 to the lifecycle events; this is wiring, not design, and is genuinely additive (nothing reads the RunStore path today, so nothing regresses).
- **How:** Call `record_run_started`/`record_run_update`/`record_pending`/`clear_pending`+`record_terminal`/`record_cleanup` at the matching lifecycle points in `orchestrator.mount()/run()`, the `pending_human` branch, `resume()`, and the `close()`/finally path — each wrapped in try/except (never blocking the hot loop). Expose `list_runs()`/`diagnostics(run_id)` via CLI/SDK so it's reachable.
- **Classes:** C24 (durability only; live pause/resume is already PROVEN GREEN). **Risk:** Low if strictly fire-and-forget; must not add latency to the run loop. **Effort:** M · **Fixable from:** code.

**P2.5 — Doctor-time driving-LLM health probe.** *(PLAUSIBLE, D8-F7)*
- **Problem:** Model choice is a flat env read (`llm_policy.py` ~591 default `gemini-2.5-flash`; ~742 openai). The original silent "every action completed with zero work" bug was an upstream model-name 400; nothing catches a future default-model deprecation proactively. `e435e6d` added a doctor check only for the rendering proxy.
- **Why it works:** Surfaces the exact silent-degradation failure mode before a run, at zero cost to the run loop.
- **How:** Add `_check_driving_llm` in `connect.py` analogous to `_check_reader_proxy`: a minimal `async_call_llm` ping against the configured endpoint/model at `doctor` time (WARN, not fail).
- **Classes:** all (defensive). **Risk:** Low. **Effort:** S · **Fixable from:** env/code.

**P2.6 — Model-tier selection per goal complexity (env override preserved).** *(PLAUSIBLE, D7-F6)*
- **Problem:** No per-goal tier selection exists; the campaign's own evidence shows C17a needs a stronger tier (flash loops on a `<select>`), C15 benefits from the pro planner, C17d is fine on flash — but this is solved today only by an operator manually re-exporting an env var between runs, which can't serve a single mixed-goal `run()`.
- **Why it works:** Converts an operator-manual lever into an automated decision-tree node, grounded in A/B evidence, targeted at the classes where tier genuinely mattered (C15/C17a/C17d) rather than the model-invariant tail.
- **How:** Add `_select_model_tier(goal, route_plan) -> str` in `llm_policy.py`, consulted at the model-lookup sites as a default **only when no explicit env override is set** (env remains the ceiling/floor). Reuse the consolidated goal classifier (P3.5). TDD against the 24-class goal corpus. Keep it a generic complexity signal, not a per-class branch.
- **Classes:** C15, C17a, C17d (improves); explicitly **not** claimed for C6/C13/C19/C20 (model-invariant per A/B). **Risk:** Low-Medium. **Effort:** M · **Fixable from:** code (stronger model may be an env/user cost).

**P2.7 — Re-run the 3-driver A/B for C13/C19/C20 AFTER P1.1–P1.4 land.** *(PLAUSIBLE verification-ordering, D1-F6)*
- **Problem:** The "model-limited" verdict for C13/C19/C20 rests on Jul 18 single-driver evidence predating the read-tool fixes and the P1.1 truncation fix. C20 in particular is partly code-fixable (P1.2).
- **How:** Re-use `c6_gemini*.py` as templates, retarget C13/C19/C20, run across Kimi-K2.7-Code / gemini-2.5-pro / gemini-3.6-flash **after** P1.1–P1.4. Only credit "needs stronger model" if the loop persists identically post-fix. Also quantify whether C6's mount reaches the ≥20-tool threshold P1.1 needs (open gap).
- **Classes:** C13, C19, C20 (re-verify). **Risk:** Low (verification step). **Effort:** research · **Fixable from:** mixed.

**P2.8 — Re-profile fast-fill against C15.** *(CONFIRMED process gap, D2-F4)*
- **Problem:** The 19.6s `human_type` figure is **pre-fix** (`c15prof.log` mtime 02:10; fast-fill `0dec8d0` landed 02:17). The `.fill()` mechanism is unit-tested but never re-profiled against C15.
- **How:** Re-run `c15_profile.py` (or a bounded hermetic repro) at `0dec8d0`+ and record the post-fix `input_wikitext_source_editor` cost; update the campaign record.
- **Classes:** C15, C17d (confirmation). **Risk:** none (process). **Effort:** S · **Fixable from:** code (re-profile).

---

### P3 — Research-grade: heavy-SPA hydration + vision + architecture hygiene

> These are decomposed, multi-increment efforts. None is a one-shot fix; each should be implement→gate→commit. Attempting them big-bang previously caused reverts (Task 4A).

**P3.1 — Re-enable the observed-XHR promotion loop for `run()` as non-blocking.** *(CONFIRMED disabled, D3-F1 / D7-F2)*
- **Problem:** `orchestrator.py:1465` hardcodes `mount(probe='off')` for `run()` — the only live-agent entrypoint. The Task-8 loop (`probe.py` `run_probe_loop`/`promotion_gate`) is built and tested but never fires for C10/C11/C25. `0971009` disabled it because a 30s **blocking** pre-action probe tipped heavy pages over budget.
- **Why it works:** Infrastructure already exists; this is scheduling. Making it background/small-budget preserves the perf win while restoring tier-C promotion.
- **How:** Replace the binary switch with a conditional: when structured tools are thin and a browser launched, spawn `_run_probe_loop_bounded` (sdk.py ~5068) as an asyncio task alongside the agent's first turn, consulted between turns via `_promote_probe_capabilities_into_registry`. **Concurrency risk (flagged):** two consumers of one Playwright page can race — needs a dedicated probe tab/handoff protocol and a hermetic FakePage concurrency test.
- **Classes:** C10, C11, C25 (necessary, not sufficient — see P3.3). **Risk:** Medium-High (concurrency). **Effort:** L · **Fixable from:** code.

**P3.2 — Settle-for-widget deblock: recompile when goal-relevant inputs are absent.** *(PLAUSIBLE, D3-F2)*
- **Problem:** `_deblock_underpopulated_compile` (sdk.py ~1976–2031) only triggers on a near-empty tree (≤15 nodes). Kayak's tree is rich (84 tools) but the From/To search inputs hydrate after compile — a rich-but-wrong tree never trips it.
- **Why it works:** Targets the actual failure mode (widget absent despite a populated tree) using the bounded `wait_for_function` poll pattern the codebase already trusts; gating on zero-input-tools keeps cost at zero for normal pages.
- **How:** Add a sibling trigger called from `_compile` after the existing deblock: if zero `type`/`input_*` tools AND zero multi-field `submit_form` tools on an interaction-worthy page, run one bounded `page.wait_for_function` poll on visible input/combobox/searchbox count, then one `refresh_schemas` recompile if the count grew.
- **Classes:** C10, C11, C25. **Risk:** Medium. **Effort:** M · **Fixable from:** code.

**P3.3 — Verifier-gated fill-once-then-observe probe extension.** *(PLAUSIBLE, D3-F4 — the reason P3.1 alone is insufficient)*
- **Problem:** `probe.py`'s navigation primitive only navigates to a candidate `meta.url` and never auto-submits a mutating form (by design). Kayak/Ticketmaster results XHR only fires after a typed search submission, so re-enabling the loop cannot reach it.
- **Why it works:** Reuses all existing verification discipline (`promotion_gate`, `CompiledCapabilityVerifier`, `classify_http_operation`); only *which* action may trigger an observation changes, not how promotion is decided — so no safety/fabrication guarantee weakens.
- **How:** Extend `run_probe_loop`'s action branch (probe.py ~926–963) to permit ONE bounded, read-classified (per `classify_http_operation` on the resulting request) form-fill+submit per session using goal-derived/placeholder values, promoting only through the unchanged `promotion_gate`.
- **Classes:** C10, C11, C25. **Risk:** Medium-High (crosses the mutating-action boundary — must stay read-classified). **Effort:** L · **Fixable from:** code.

**P3.4 — Instrument `enclave.close()` sites before designing any kayak page-teardown fix.** *(SPECULATIVE, D3-F3 — re-verify)*
- **Problem:** Campaign asserts kayak's `enclave.page` is None post-mount, but static reading found no code path where a successful mount closes/nulls the page. Unresolved empirical-vs-code gap.
- **How:** Add stack-trace logging at every `enclave.close()` call site (`enclave.py` ~1006; `sdk.py` ~2449, ~5515) and re-run the kayak repro live to capture which site fires. **Do not code a fix from the static read alone.**
- **Classes:** C10/C11/C25 (diagnostic). **Risk:** Low (instrumentation). **Effort:** S · **Fixable from:** code.

**P3.5 — Consolidate goal classification into one testable module.** *(PLAUSIBLE, D7-F3)*
- **Problem:** Three independent, uncoordinated classifiers — `sdk._goal_requires_browser_action`, `llm_policy._goal_seeks_a_value`, `orchestrator._forced_readonly_primary_route`/`_is_read_only` — answer overlapping questions with no shared vocabulary or cross-consistency test. This scatter is the class of bug behind the guard-scope regression.
- **Why it works:** One `classify_goal(goal) -> GoalClassification` used by all three call sites removes silent disagreements and gives the directive's asked-for "testable decision tree" a single artifact.
- **How:** Extract the three into `hydra_aci/runtime/goal_classifier.py`; each call site becomes a one-line delegation (pure refactor, behavior-preserving). Add one test running the classifier against the 24 real goal strings. Leave the mount() tier ladder as-is (already clean/single).
- **Classes:** underpins C4/C6/C7/C8/C9/C13/C19/C20 correctness + enables P2.6. **Risk:** Medium (refactor). **Effort:** M · **Fixable from:** code.

**P3.6 — Explicit sub-goal checklist for multi-step goals.** *(SPECULATIVE, D1-F5)*
- **Problem:** No structure records which named sub-step is done; the loop is flat over history + regex heuristics, so long-horizon persistence (C13, C19) depends on the model re-deriving progress from a growing transcript.
- **Why it works:** Turns "have all N sub-tasks finished" from a repeated inference into small, explicit, Hydra-computed state the model reads off — reducing load on *any* driving model.
- **How:** Extend `_goal_has_multiple_actions` into a clause LIST; thread a checklist dict through `_agent_loop` alongside existing trackers; render it at the top of each prompt; mark a clause DONE **deterministically from recognized evidence** (reuse P1.2's evidence vocabulary), never from self-report.
- **Classes:** C13, C19 (general affordance for all models). **Risk:** Medium-High — new architecture; heuristic clause segmentation can mis-mark done. Must supplement, not replace, evidence-based verification. **Effort:** L · **Fixable from:** code.

**P3.7 — Vision-in-the-loop capability (net-new).** *(CONFIRMED scoping, D4-F6)*
- **Problem:** The only vision path (`_derive_answer_from_image`, orchestrator ~1967) is a post-hoc single-screenshot answer-derivation fallback; the tool-selection prompt is text/AXTree-only. An eBay "which image matches" task needs decision-time multi-image comparison, which does not exist.
- **How (out of scope for this pass):** A new `visual_locate`/`compare_images` tool callable mid-run passing 2+ image regions to a multimodal model; a multimodal planning turn when a visual sub-goal is detected; candidate-image enumeration from AXTree img nodes + bounding boxes. Leave the existing answer-derivation vision fallback as-is.
- **Classes:** C22. **Risk:** Large capability, orthogonal. **Effort:** research · **Fixable from:** code (large).

**P3.8 — Per-item upstream supersession decisions.** *(CONFIRMED, D7-F5)*
- **Problem:** `upstreams.lock.json` shows `stealth`(Camoufox/Patchright)/`authlib` `not_activated`, `mcp` `off` (no `import mcp` anywhere — hand-rolled JSON-RPC). Native substitutes already exist (H5 stealth, `auth/oauth.py` PKCE). The original big-bang adoption was reverted.
- **How:** Record explicit dispositions: mark Camoufox/Patchright and Authlib `superseded_by_native` (audit `oauth.py` test coverage first); finish MCP as a **narrow transport-only** increment (swap the hand-rolled STDIO loop in `mcp_server.py` for the SDK's `Server`/`stdio_server`, leaving `mcp_engine.py` semantics untouched), gated by the existing MCP conformance suite, in a single-purpose commit.
- **Classes:** infra (bears on C17b/C17c/C18 only indirectly). **Risk:** Medium (MCP transport). **Effort:** M · **Fixable from:** mixed.

**P3.9 — Shared Tier enum + monotonicity test.** *(SPECULATIVE, D7-F7)*
- **Problem:** The A1–F ladder is real but implicit across modules, connected only by prose comments; no artifact asserts escalation only moves forward.
- **How:** Add a `Tier` classification to `data/provenance.py` mapped from each rung's existing `method` string; one cross-module test walking mount()+probe()+scrape() for one URL asserting tier monotonicity. Documentation/testability only.
- **Classes:** none directly. **Risk:** Low. **Effort:** S · **Fixable from:** code.

**P3.10 — CAPTCHA terminals: record, do not re-attempt in one shot.** *(CONFIRMED terminals conditional, D4-F4)*
- **Problem:** C18 (wine.com DataDome, `mfa_required` on navigate, reproduced on residential IP) and C17b (GitHub signup captcha/403) have no solver portfolio — Task 4A was reverted (~37 failing tests). `challenges/detector.py` is detection-only.
- **How:** Record as TRUE terminals **conditional on "no CAPTCHA-solving capability."** If ever pursued, it is a decomposed, research-grade Task-4A redo (keyless local solver registered in `detector.py`'s FSM), never a quick patch, never a paid API with stored keys.
- **Classes:** C18, C17b. **Risk:** high (revert precedent). **Effort:** research · **Fixable from:** unfixable-terminal within HARD RULES.

---

## 2. PER-CLASS TABLE (all 24; C17 shown as a/b/c/d)

| Class | Site | Current status | Root blocker | Prescribed fix | Expected outcome | Dependency |
|---|---|---|---|---|---|---|
| C1 | api.github.com | genuine-green (intermittent) | GitHub 60/hr per-IP rate limit when shared IP exhausted | P2.1 (per-host auth via H6); P2.3 doc | Green on clean IP; ~5000/hr with token | env (token/clean IP) |
| C2 | news.ycombinator.com | genuine-green | none | — | Stays green | already-green |
| C3 | api.github.com (linux) | env-blocked | GitHub per-IP unauth rate limit | P2.1; P2.3 | Green with token/clean IP | env |
| C4 | python.org | genuine-green | prior read re-query thrash (mitigated) | P1.6 | Stays green, less thrash | already-green |
| C5 | public time API | genuine-green | none | — | Stays green | already-green |
| C6 | python.org + Wikipedia | model-limited | model won't reach for 2nd-source tool; compounded by read_web_page dropped from prompt (P1.1) | P1.1, P1.3, P1.6; re-affirm via P2.7 | Affordances land; ceiling re-tested; likely still model-bound | mixed (model) |
| C7 | MDN flatMap | genuine-green | none (full-page-return removes re-filter loop) | P1.6 | Stays green | already-green |
| C8 | Wikipedia Python | genuine-green | none | P1.6 | Stays green | already-green |
| C9 | books.toscrape (science) | genuine-green | star rating needs browser DOM (used); reader-proxy env risk | (monitor D8-F9 r.jina.ai risk) | Stays green | already-green |
| C10 | kayak flights | heavy-spa | search widget not in AXTree (late hydration); probe=off; typed-search XHR unreachable | P3.1 + P3.2 + P3.3 (all three) | Reachable only after full cluster lands; not this pass | code (research) |
| C11 | ticketmaster | heavy-spa | same late-hydration/typed-search-XHR as C10 | P3.1 + P3.2 + P3.3 | Same as C10 | code (research) |
| C12 | api.stackexchange.com (SE-API) | genuine-green | SO HTML is Cloudflare-403 (env); passes via SE-API substitution | P2.2 (robustness only) | Stays green; P2.2 won't flip SO-HTML | already-green |
| C13 | news.ycombinator.com | re-verify | multi-step locate persistence; Jul 18 evidence pre-dates read fixes + P1.1 | P1.1, P1.3, P3.6; then P2.7 | Re-A/B before crediting model ceiling | mixed |
| C14 | github.com/.../issues | env-blocked | GitHub per-IP rate limit (labels) | P2.1; P2.3 | Green with token/clean IP | env |
| C15 | en.wikipedia Sandbox?action=edit | perf-bound | ~64s mount (18s wasted scout) + uninstrumented mount/nav/compile; first-LLM latency provider-side | P1.4, P1.5, P2.8 | Mount ~18s+ faster; diagnosable; likely within budget | code |
| C16 | openstreetmap directions | genuine-green | none | confirm P1.4 stays neutral for this deep-URL | Stays green | already-green |
| C17a | kff.org calculator | other (needs tier) | native `<select>` form; flash loops | P2.6 (model tier) | Green on stronger tier | mixed (model/code) |
| C17b | github.com/signup | terminal | GitHub anti-bot captcha/403 (residential-reproduced) | P3.10 (record terminal) | Honest terminal (no solver) | unfixable-terminal |
| C17c | (settings, max_steps=0) | terminal-by-design | no owned-sandbox creds (HARD RULE 2) | — (external creds via H6 JIT only) | Honest non-attempt | external-user |
| C17d | theguardian.com/email-newsletters | perf-bound | heavy-page perf | P1.4, P1.5, P2.6 | Faster mount; likely within budget | code |
| C18 | wine.com | terminal-ratified | DataDome hard block (residential-reproduced) | P3.10 (record terminal) | Honest terminal (no solver) | unfixable-terminal |
| C19 | books.toscrape (11-step) | re-verify | long-horizon persistence; Jul 18 evidence pre-dates read fixes + P1.1 | P1.1, P3.6; then P2.7 | Re-A/B before crediting model ceiling | mixed |
| C20 | quotes.toscrape/js | integrity-suspect → code-fixable | evaluate_js result under `result['result']` invisible to verifier + grounding guard | P1.2 (+P1.1) | Genuinely-retrieved count can verify | code |
| C21 | wolframalpha | re-verify | derivative answer not re-verified this campaign | (hermetic/live re-check) | Confirm green/terminal | mixed |
| C22 | ebay image search | vision | no decision-time multi-image vision capability | P3.7 (net-new, out of scope) | Not closed this pass | code (large) |
| C23 | linkedin people search | genuine-green | none (typed robots refusal is PASS) | — (general mechanism) | Stays green | already-green |
| C24 | saucedemo | genuine-green | none live; in-memory resume can't survive process restart | P2.4 (durability, additive) | Stays green; cross-process resume added | code |
| C25 | eventbrite | heavy-spa | ticket-selection late-hydration; service-fee needs post-interaction XHR/DOM | P3.1 + P3.2 + P3.3 | Same cluster as C10/C11 | code (research) |

---

## 3. SEQUENCING (by leverage + dependency)

1. **P0.1** — scope the repeated-read guard + reconcile `test_run_respects_max_steps` explicitly (restore identical-args body); keep both guard-behavior tests green.
2. **P0.2** — run the full **no-`-x`** hermetic suite over the dirty tree; capture a fresh green log; adopt the grep-derived regression-net rule. *No P1+ work lands until this is green.*
3. **P1.6** — ratify the two uncommitted diffs in the same commit series as P0.1 (they interact with the guard).
4. **P1.1** — unify prompt truncation (highest class-count leverage: C6/C13/C19/C20/C10/C11/C25).
5. **P1.2** — evaluate_js evidence recognition (unblocks C20 in code).
6. **P1.3** — fix read-loop nudge tool names (compounds P1.1).
7. **P1.4 + P1.5** — scout skip + mount/nav instrumentation and goto bound (C15/C17d perf).
8. **P2.3** — mark F-08 resolved (doc, unblocks clean attribution).
9. **P2.1** — per-host auth seam (C1/C3/C14) — code seam now; token supplied externally.
10. **P2.4** — RunStore wiring (C24 durability, additive).
11. **P2.5 / P2.2** — doctor LLM probe; Cloudflare fail-open (robustness).
12. **P2.6 + P3.5** — goal-classifier consolidation, then model-tier selection (C15/C17a/C17d).
13. **P2.8 + P2.7** — re-profile fast-fill; re-run 3-driver A/B for C13/C19/C20 on the fixed code (before any "needs stronger model" investment).
14. **P3.4** — instrument enclave.close() and reproduce the kayak teardown live.
15. **P3.1 → P3.2 → P3.3** — heavy-SPA cluster, in that order (probe alone is insufficient), each implement→gate→commit (C10/C11/C25).
16. **P3.6 / P3.8 / P3.9** — sub-goal checklist; upstream supersession + MCP transport; Tier enum.
17. **P3.7** — vision-in-the-loop (C22), research-grade.
18. **P3.10** — record C18/C17b as terminals; do not re-attempt Task 4A big-bang.

---

## 4. Realistic ceiling (this machine/IP, current models)

- **Closes in code this pass:** C20 (P1.2), the red suite (P0.1), and materially faster C15/C17d (P1.4/P1.5). Keeps the ~14 genuine-green and C24 intact.
- **Stays env-bound:** C1/C3/C14 — no code beats a per-IP quota; needs a token or clean IP.
- **Stays model-bound:** C6 (only truly A/B-proven); C13/C19 pending re-A/B (P2.7) — do not invest in "stronger model" until re-tested on fixed code.
- **Research-grade, will not close this pass:** C10/C11/C25 (heavy-SPA cluster), C22 (vision).
- **True terminals within HARD RULES:** C17c (no creds by design), C17b/C18 (anti-bot, no solver portfolio).
- **Re-verify:** C21 (unanalyzed this campaign).

## 5. HARD-RULE compliance

- No hardcoded class branches: every fix is a general capability (per-host auth, generic scout gate, evidence-field recognition, complexity-based tier). ✔
- No stored secrets: P2.1/P2.4 use H6 JIT lookups only; tokens are user-provided env, never committed. ✔
- No weakened/skipped tests: P0.1 restores the original identical-args test and reconciles the guard in a documented commit; guard-behavior tests stay green. ✔
- No fabrication: P1.2 strengthens (not shortcuts) verifier/grounding; P3.3 keeps `promotion_gate` unchanged. ✔
- Local-only, never push. ✔

## 6. Open gaps the executor must resolve (do not skip)

1. Quantify whether C6's python.org/Wikipedia mount reaches the ≥20-tool threshold P1.1 needs; if not, P1.1 does not explain C6 specifically.
2. Capture a fresh full **no-`-x`** suite log — "exactly one failure" is currently unproven (0-byte log; prior run used `-x`).
3. Produce a live repro artifact for the P1.1 prompt-truncation drop (verified by code reading only so far).
4. Instrument `enclave.close()` and reproduce the kayak `page=None` claim before designing P3.x teardown fixes.
5. Make the guard-scope contract decision explicit in a commit (scope to reads AND restore the original test — the recommended path).
6. **Re-commission the D5 integrity-verification dimension** — the anti-fabrication grounding guard's shortcut-proofness, `TraceVerifier` robustness, and hollow-success demotion have NOT been independently adversarially audited (D5 delivered only placeholder content). Do this before trusting any "verifiers are shortcut-proof" claim.
7. Re-verify C21 (wolframalpha) hermetically or live.