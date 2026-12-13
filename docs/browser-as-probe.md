# Browser-As-Probe

Hydra's browser is not supposed to be the main reasoning interface. It is a
governed discovery instrument: launch only when structured surfaces are thin,
observe app state and network behavior, compile new capabilities, verify each
one out-of-browser, promote only what verifies, then stop as soon as a direct
machine-usable route is available.

The probe foundation lives in `hydra_aci/probe.py`. It is an orchestrator, not
a ninth Head — it composes mounted-session artifacts from Heads 1-8 (canonical
capabilities, the route plan, H3 observed endpoints, H5's action-permission
gate, H6's opaque auth handles, H7 challenge events, and H8 persistence hooks).

## Two entry points, one decision core

`probe.py` exposes two functions built on the same stop-condition core
(`probe_site`):

- **`probe_site(url, session, budget, ...)`** — a pure, single-pass decision
  function evaluated once against a mounted-session snapshot. It never
  touches a browser; it only classifies already-known capabilities as direct
  vs. browser-action, summarizes stable navigation candidates (`html_link`,
  `download`, `route_transition`), and computes a `stop_reason`.
- **`run_probe_loop(url, session, budget, *, engine=None, verifier=None,
  executor=None, step_limit=None)`** — the real iteration: **observe ->
  compile -> verify -> promote -> stop**. Each step re-evaluates
  `probe_site`'s stop conditions (plus Wave-2 additions below) before doing
  anything else, so if a sufficient direct route already exists the loop
  returns immediately without ever launching a browser.

`ProbeResult` (the return type of both) carries discovered capabilities split
into `direct_capabilities` / `browser_action_capabilities`, an
`observed_endpoints` summary, `should_continue_browser`, a `stop_reason`, a
redaction-safe `replay_trace_id` (a SHA-256 hash of the target, never the raw
URL/domain string), and a `trace` of step-level metadata only — hashes,
counts, and stop reasons, never page content or secret values.

## The observe -> compile -> verify -> promote -> stop loop

`run_probe_loop` (`hydra_aci/probe.py:730-932`) runs a bounded step loop:

1. **Observe** — H3's `NetworkSniffer` is attached before any navigation
   (`probe.py:775-782`), and each step collects newly-seen requests via
   `_collect_observations`, keyed by `METHOD:host+path` so repeats never
   double-count (`_obs_key`, `probe.py:371-375`).
2. **Compile** — every new observation is turned into a `PromotionCandidate`
   (`_build_candidate`, `probe.py:410-431`): method, URL, an inferred
   `url_template`, any header params the request carried, and — if the
   request needed auth — an **H6 opaque auth handle** resolved by
   `_resolve_auth_handle` (`probe.py:378-407`). This function never returns a
   literal secret; it only returns `{"header": ..., "vault_key": ...}` when
   `SecurityVault.is_secret_allowed` says a handle is scoped to this domain.
   No handle means the candidate stays `auth_required` and unbound.
3. **Verify** — the candidate is handed to a
   `hydra_aci.verifier.CompiledCapabilityVerifier.verify_compiled` instance
   (`verifier.py:459-620`), which re-issues the compiled binding **out of
   browser** (`page=None`, the same call shape
   `HydraSDK._execute_registry_entry` uses for direct HTTP bindings) and
   compares the fresh response's inferred JSON Schema against what H3
   observed live. This is not the same thing as a passing in-browser
   observation: replay equivalence is the actual gate.
4. **Promote** — only candidates that pass `promotion_gate`
   (`probe.py:674-727`) are appended to `session["capabilities"]`.
5. **Stop** — the loop's own stop conditions (below) are re-checked every
   step; once a verified direct route exists, `_suspend_browser` is called
   to close/stop the enclave (`probe.py:648-659`, `920-926`).

Every browser effect the loop takes — one bounded navigate per step, plus
optional bounded action candidates from H2 — is routed through Head 5's
`is_probe_action_permitted` gate (`heads/head5_camouflage.py:560`). The loop
never auto-submits a mutating form and never invents a click target outside
H2's stable candidates.

## `promotion_gate`: the fail-closed choke point

`promotion_gate` (`hydra_aci/probe.py:674-727`) is the single place a
candidate is allowed to become a direct capability. It returns `True` only
when **all** of the following hold — any one failure and the candidate is
dropped, never partially promoted:

- `candidate.observation.response_schema` is present (schema validation was
  possible at all).
- `candidate.auth_required` is `False`, **or** already bound to an H6 handle
  — never satisfied by a literal secret default.
- `candidate.observation.origin` is a member of `allowed_origins` (the
  origin-escape guard — see below).
- `verifier_result.status == "verified"` and `verifier_result.passed is
  True` — an in-browser-only success is not enough; the out-of-browser
  replay must have actually matched.

## Stop conditions

`probe_site`'s base stop conditions (checked every step):

- a structured route with confidence `>= budget.min_goal_confidence` already
  exists (`structured_match`)
- time budget exhausted (`time_budget_exhausted`)
- action budget exhausted (`action_budget_exhausted`)
- request budget exhausted (`request_budget_exhausted`)
- H7 reports a blocked/detected/pending challenge (`challenge_detected`)

`run_probe_loop` adds three Wave-2 conditions, each governed by a
`ProbeBudget` field (`probe.py:60-89`):

- **origin-escape** (`max_origin_escapes`, default `0`) — any candidate whose
  URL resolves to an origin outside `_allowed_origins` (the mount target's
  origin, the session's declared `target`, plus any explicit
  `session["allowed_origins"]`) increments this counter; exceeding the budget
  stops the loop with `stop_reason="origin_escape"`.
- **policy-denied** (`max_policy_denials`, default `1`) — a candidate action
  Head 5's `is_probe_action_permitted` refuses (e.g. a mutating side effect)
  increments this counter instead of being silently skipped forever.
- **info-gain-stall** (`max_stalled_steps`, default `3`) — a step that
  observes no new request (`info_gained=False`) counts toward a stall;
  hitting the budget stops the loop with `stop_reason="no_information_gain"`
  rather than spinning on a page that has nothing left to teach the probe.

When none of these apply, `run_probe_loop` keeps going with
`stop_reason="continue_browser_probe"`.

## Budgets

`HydraConfig` exposes default probe limits surfaced as `ProbeBudget` fields:

- `probe_default_budget_seconds` (`HYDRA_PROBE_DEFAULT_BUDGET_SECONDS`)
- `probe_default_budget_actions` (`HYDRA_PROBE_DEFAULT_BUDGET_ACTIONS`)
- `probe_default_max_requests` (`HYDRA_PROBE_DEFAULT_MAX_REQUESTS`)
- `probe_stop_on_structured_match` (`HYDRA_PROBE_STOP_ON_STRUCTURED_MATCH`)
- `probe_min_structured_caps_to_skip` (`HYDRA_PROBE_MIN_STRUCTURED_CAPS_TO_SKIP`)

The SDK converts those settings into `ProbeBudget` for `mount()` and
`probe()`.

## SDK surface

`mount(..., probe="auto")` is the default. `auto` records a probe decision
when the mounted catalog is structurally thin or lacks a direct route. Use
`probe="off"` to mount without probe decision metadata and `probe="always"`
to force a decision.

`probe(target, goal=...)` mounts with `probe="off"`, then calls the probe
orchestrator explicitly and persists the resulting `probe_result` in H8 probe
memory beside the existing direct-vs-browser capability split.

## Honest current-state and limitations

- The out-of-browser replay verifier (`CompiledCapabilityVerifier`) only
  handles read-only bindings: it explicitly refuses (`status="error"`) to
  re-issue anything `classify_http_operation` does not classify as
  `SideEffect.READ_ONLY`, so mutating or destructive candidates are never
  auto-replayed as a verification step.
- Schema-equivalence is structural, not semantic: `_schemas_equivalent`
  (`verifier.py:61-112`) checks that every *required* field name from the
  observed schema is present in the fresh reply with a matching top-level
  JSON type. New fields are accepted as harmless drift; it does not attempt
  deeper value-level or business-logic equivalence.
- The loop's action selection is limited to H2's stable navigation
  candidates and Head-5-approved bounded actions — it does not yet do
  general-purpose exploratory clicking, form-filling, or multi-page task
  completion.
- Whether this loop resolves a workable path across "the web" at large is
  the project's stated **north-star hypothesis**, not a measured statistic
  today — see `README.md`'s "the 95% problem" framing and
  `benchmarks/claims.json`'s `browser_probe_north_star` claim, which renders
  only as the gated placeholder (`scripts/render_claims.py`) until a
  competitive-evidence gate is actually satisfied.
