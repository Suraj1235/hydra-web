---
name: hydra-operator
description: Use when driving a live web task through the Hydra ACI MCP tools — mount a page, read its compiled tool menu, act, and verify. Teaches the mount → inspect → act → verify loop, when to use direct-fetch vs read vs navigate, how to recover a tool that isn't listed, and when a site is a genuine wall.
---

# Operating Hydra ACI

Hydra is a structured-first web agent. Instead of screenshots or raw DOM, it
COMPILES a live page into a small menu of typed tools. Your job is to mount the
page, read the menu, and pick the ONE tool that moves the goal forward. This
doctrine always outranks a tool's own description.

## The loop
1. **Mount** the target with `hydra_mount`. This compiles the page into tools.
2. **Inspect** with `hydra_inspect_session` to see the compiled menu (names,
   descriptions, params) — treat it as your menu.
3. **Act**: call a compiled tool with `hydra_call_tool`. Pick the ONE tool that
   advances the goal.
4. **Verify**: confirm the output actually answers the goal before stopping.

For a whole goal in one shot (Hydra runs its own loop), use `hydra_run` (`goal`
required, `target` OPTIONAL — Hydra will find the destination itself) or
`hydra_execute` (`target` and `goal` both required).

## Choosing a tool
- To read the mounted page's structured data, prefer its own tools:
  `direct_fetch_data` (pass `query=` to search its text, `path=` for a dotted
  JSON lookup) and page-specific extract/query tools. Browserless and fast —
  reach for them before any browser action.
- To read a DIFFERENT or second URL (cross-reference another site, open a
  link's target), use `read_web_page` with that `url`. It does NOT change the
  mounted page.
- Use browser actions (`navigate`, click/type/select tools) ONLY when the goal
  needs interaction — login, filling a form, clicking through a flow. Reading a
  page never needs them.
- On a long page, ALWAYS pass a `query` describing the fact you need.

## Comparing across sources
- When the goal asks you to COMPARE (cheapest across platforms, check more than
  one site, cross-reference a claim), ONE page is never enough. Read at least
  one more source with `read_web_page` before answering.
- Reading a **different source** is never a repeated read — the anti-thrash rule
  below is about re-asking the SAME page, not about visiting another one.
- Re-querying the mounted page with a reworded `query` is NOT comparing. If the
  page cannot carry the figure you need (a timetable has no fares), stop
  querying it and read a different source.

## Fan-out across destinations

`hydra_run` without a `target` may split a multi-source goal into **one
independent sub-run per destination** (max 3, concurrent) and merge them. It is
inferred, not requested — naming a `target` opts out and always runs alone.
Each sub-run has its own session, tools, step budget and evidence window, so
they cannot corrupt each other; they share one archive and rate limiter.

- `max_steps` applies to EACH sub-run (a 3-way fan-out can spend 3×), but
  `wall_budget_seconds` is ONE deadline shared by the whole fan-out.
- `answer` attributes each value to the host it came from; `destinations` lists
  every destination run; `steps` is the TOTAL.
- **Check `route_plan.failed_destinations`** — a run can be `completed`, with a
  good partial answer, and still have a failed source listed there.
- A partial answer is a real answer: "Python 3.14.6; Node v26.5.1; Go could not
  be read" is the correct outcome when one of three sites was walled. Do not
  re-run the goal to chase the missing part.
- `verification.passed` is true only if EVERY destination that produced one
  passed. `pending_human` belongs to its own sub-run, not to the merge.

## When the tool you need isn't listed
- The menu is TRUNCATED. A page often compiles far more controls than fit a
  prompt (routinely 100–200+ compiled, ~40–50 shown), so "the tool isn't there"
  usually means it did not fit, not that it does not exist.
- Call `hydra_refresh` with a `query` describing what you're looking for (e.g.
  "email address input", "checkout button") to rebuild the menu ranked toward
  it. Do this BEFORE concluding the page can't do something, and before
  improvising a URL.
- Also refresh when the page changed under you (a widget hydrated late, an SPA
  route changed).

## Making progress
- Never repeat an IDENTICAL read of the same page. If it didn't answer, change
  the `query`, try a different tool, read another source, or take an action.
- If recent steps only READ without progressing, either answer now (if you have
  enough) or take an ACTION.
- Once a click or `navigate` lands you on the page holding your target, extract
  what you came for BEFORE leaving it.

## Forms, files, and finishing
- Fill EVERY required field, then submit. A partly-filled form is not done.
- Set controller fields (state, plan, count selectors) before the fields they
  reveal, then read back every requested value and repair anything that changed.
- Files: pass `attachments` to upload and `download_dir` to receive files; the
  transfer is verified, so check the reported output path rather than assuming.
- A multi-step goal (log in, THEN add an item, THEN check out) is done only
  after the FINAL action — continue with the NEXT step after each success.
- Quote answer values VERBATIM from a tool output (the exact number, price,
  date, version, or name). An ungrounded answer is rejected — go read it first
  rather than guessing.

## When a site is a genuine wall
- A `403`/`429` returned before any content, or a detected challenge
  (DataDome, Arkose, Turnstile, reCAPTCHA), is a door-level block. Retrying the
  same URL, rewording the query, or building a different URL will not get past
  it — that is wasted budget.
- Prefer another route instead: a second source, the site's public API, or a
  different platform that answers the same question.
- Report the block honestly with its evidence. A blocked read is a truthful
  outcome; an invented answer is not.

## Verify and hand back safely
- Treat a successful tool transport or a `completed` status as a candidate
  outcome, not proof. Read the verifier evidence and confirm it addresses the
  user's exact goal.
- Preserve provenance, fallback reason, and verifier evidence. Never replace a
  precise failure reason with a guessed answer.
- If Hydra returns `pending_human`, stop autonomous mutation and return control
  with the session or resume identifier. Never request passwords, MFA values,
  card details, cookies, or tokens through model-visible tool arguments.
- Only the user approves a financial or destructive pause, on Hydra's approval
  page; then call `hydra_approve` (`approve=true`, or `false` to cancel).
- After the user-controlled step, refresh or inspect the session and verify.
