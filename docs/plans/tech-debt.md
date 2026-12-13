# Tech Debt Ledger

Running list of known gaps flagged during slice work but out of scope to fix inline
(per master plan Section 6: "No drive-by refactors. Ugly code outside the slice →
`docs/plans/tech-debt.md`."). Each entry: what, why it's deferred, when to revisit.

---

## `auth_replay.py` secret-field classifier is too narrow

**What:** `_descriptor_is_secret` in `hydra_aci/auth_replay.py` only classifies a field as
secret when `field_type`/`role` is literally `"password"`. Fields with other
secret-shaped roles (`otp`, `pin`, `ssn`, `security_answer`, ...) would fall through
to plaintext `camouflage.human_type` instead of routing through H6's
`vault.inject_secret`.

**Why deferred:** flagged by the independent verifier during §7-C completion
(2026-07-08). Currently **inert** — `grep` shows no live (non-test) caller of
`archive.save_auth_pattern` exists yet, so no auth pattern with a non-"password"
secret role can reach this code path today. Fixing it now would be speculative
hardening ahead of the writer that would actually exercise it.

**Revisit when:** a real auth-pattern writer is built (H1/H5 observing and storing a
live login flow, rather than only replaying one seeded by a test or `import_memory`).
At that point, widen `_descriptor_is_secret` to a blocklist-fragment match consistent
with `hydra_aci/action_executor.py`'s `SENSITIVE_PATTERNS`/`_is_sensitive_field` (reuse
that list rather than inventing a second one), and add a test proving a non-password
secret role is routed through `vault.inject_secret`, not `camouflage.human_type`.

---

## `sdk.run()` unconditionally launches a browser, bypassing structured-first routing

**What:** `HydraSDK.run()` (`hydra_aci/sdk.py:2176`, the LLM-agnostic agentic
multi-step loop) calls `context.select_route("browser_control", reason="run loop")`
and starts the browser enclave (`hydra_aci/sdk.py:2230`, `:2241`, `:2243`) as its
first action, **before** Head 1 structured discovery runs. Confirmed with a real
(non-dry-run) benchmark run on 2026-07-08 (`suite_run_id`
`36f8f7aa-ba0a-4eaa-a514-8fdf07d0e8f9`, see `docs/benchmarks/methodology.md`):
T1 ("list all products", answerable entirely via the refapp's `/openapi.json` +
`/api/products`) reports `browser_launched: true`, even though H1 discovers a
usable OpenAPI spec. `mount()`/`compile()`/`probe()` do NOT have this problem —
they correctly implement structured-first routing (verified extensively
elsewhere this session); this is specific to the `run()` entry point.

**Why deferred:** this is a real, measured contradiction of the "browser is a
probe, not a driver" project invariant, but `run()` is a frozen public SDK
name and its exact intended semantics (is it meant to always give an LLM
policy full agentic browser control regardless of structured routes, as a
different primitive from `mount()`/`compile()`, or should it also route
structured-first?) is a genuine design question, not an obvious bug fix.
Changing behavior here without that decision risks breaking whatever currently
relies on `run()`'s always-a-browser semantics.

**Revisit when:** before or during §7-F's fuller benchmark work (where a
"browser-fallback rate" metric would surface this on every task that uses
`run()`), or whenever `run()`'s design is next touched. Get an explicit answer
to: should `run()` attempt structured routing first (matching `mount()`) and
only fall back to `browser_control` when no sufficient structured capability
exists, or is "always full agentic browser" an intentional, different contract
for this specific method that should just be documented as such?

---

## Design-note commits didn't preserve a separate red-test commit

**What:** the master plan's Section 6 says "Failing tests before implementation.
Commit them first." The §7-C completion slice (2026-07-08, commits `37b01d6`
through `a358653`) followed TDD process-wise (each task's agent wrote the test,
ran it, confirmed it failed for the right reason, then implemented) but bundled
the failing test and its fix into a single commit per task rather than committing
the red test on its own first.

**Why deferred:** the net effect (test-first discipline, full regression green,
no untested code) was preserved; only the git history's ability to show the red
state as a distinct, checked-out-able commit was lost. Not worth rewriting history
to fix retroactively.

**Revisit when:** never, retroactively — this is a process note for future slices.
When scripting multi-task workflows that mandate strict TDD, prompt each stage
explicitly to make two commits (red test, then green implementation) rather than
one, if preserving that git-level audit trail matters for a given slice.
