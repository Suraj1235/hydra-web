<!--
PRESERVED FROM AN EVICTABLE SCRATCHPAD, 2026-08-15.

⚠ THIS IS NOT THE 49k NINE-CLUSTER `COUNCIL_RULINGS.md` THE STANDING BRIEF REFERS TO.
This is one council's output -- the C2 grounding-capture rulings. It contains NO
C-REACH / C-TABLES / C-INTERACT / C-PAGINATE / C-DOCS / C-ARCHIVE / C-DETERMINISM /
C-EVIDENCE cluster rulings (grepped: zero mentions).

The nine-cluster document and `scratchpad/census_live.json` (the 453-failure census
behind objective O1) are GONE -- absent from the repo, from every session scratchpad,
and from git history. The scratchpad directory is evictable and evicted them. This file
survived only because a later session happened to hold a copy.

Committed so the same eviction cannot take it too.
-->

# COUNCIL RULINGS — C2 GROUNDING CAPTURE

**Chairman, binding.** Repo `D:\hydra_aci`, branch `main` @ `65fda19`. Read-only session: no
files edited, nothing committed, board not run.

Every ruling below carries a seam (`file:line`) and a live URL I fetched myself. Where a
seat's claim disagreed with my measurement, my measurement governs and the claim is KILLED
in §2.

---

## 0. WHAT I MEASURED (re-derived, not trusted)

All fetched by me this session, all HTTP 200 unless noted. Scripts:
`…\scratchpad\chair_verify.py`, `chair_ord.py`, `chair_hn.py`, `chair_ord2.py`, `chair_dup.py`.

### 0.1 The capture is SOMETIMES A PREFIX and SOMETIMES A PROJECTION — nothing says which

Live `https://news.ycombinator.com/` (200, markdown 17,672 chars) through Hydra's real
`_HTMLToMarkdown` + real `ActionExecutor._search_text_payload`:

| query | n | line paths | contiguous from 0? | rank markers? | rank-1 headline? |
|---|---|---|---|---|---|
| the board's literal C2 goal | 15 | `[1,3,4,6,7,9,10,12]` | NO | **no** | yes |
| `top story title #1 front page` **(a REAL recorded driver query)** | 5 | `[1,7,10,24,37]` | NO | **no** | **NO** |
| `top story title` | 15 | `[0,1,2,3,4,5,6,7]` | **YES** | **yes** | yes |
| `#1 story` | 15 | `[0,1,2,3,4,5,6,7]` | **YES** | **yes** | yes |
| `front page stories` | 1 | `[1]` | NO | no | NO |
| `title of the top ranked post` | 2 | **`[48,54]`** | NO | no | **NO** |

Two structurally different objects come out of one code path and the envelope carries no
flag distinguishing them. `lines[:2]` is a page prefix in rows 3–4 and a relevance sample
everywhere else.

**The manufactured-pass case is real.** On `title of the top ranked post` the capture
begins at line 48. Attempt 4 (`lines[:2]` over unwrapped `matches[].value`) hands
`verify_c2` two low-ranked headlines and it prints *"matched rank #1 of the CAPTURED front
page"*. That is a specific, false, rank-bearing claim.

`_STATIC_QUERY_FULL_RETURN_MAX = PROMPT_RENDER_WINDOW = 12000` (`action_executor.py:19`),
HN markdown = 17,672 > 12,000, so the full-return branch never fires for C2. Confirmed.

### 0.2 The ordinal rule binds on ONE site family

Corrected marker rule (`^(\d{1,3})\.\s*(.{0,14})$` → next anchored line), run over Hydra's
own converter output:

| page | md chars | ordinals BOUND | site's own rank markup | `<ol>` in HTML |
|---|---|---|---|---|
| `https://news.ycombinator.com/` | 17,672 | **30** | 30 `<span class="rank">` | 0 |
| `https://news.ycombinator.com/front?day=2026-08-01` | 17,697 | **30** | 30 | 0 |
| `https://news.ycombinator.com/news?p=2` | 18,599 | **29, starting at 31** | 30 | 0 |
| `https://news.ycombinator.com/newest` | 23,805 | **30 — and they are RECENCY** | 30 | 0 |
| `https://old.reddit.com/r/programming/` | 23,991 | **0** | **25** | 1 |
| `https://www.gutenberg.org/browse/scores/top` | 61,779 | **0** | 0 | **6** |
| `https://lobste.rs/` | 22,097 | **0** | 0 | 1 |
| `https://en.wikipedia.org/wiki/List_of_countries_by_population_(United_Nations)` | — | **HTTP 403** | — | — |

Verbatim HN markdown shape (my fetch, matches the brief exactly):

```
[2] '1. |  [ upvote'
[3] '](https://news.ycombinator.com/vote?id=49289112&how=up&goto=news)|  [Gemini 3.7 Flash ](https://blog.google/…'
[4] '| 618 points by  [thisisauserid ](…)'
[5] '2. |  [ upvote'
```

**The mechanism nobody in the three answers found — `hydra_aci/data/fetch_ladder.py:642-644`:**

```python
if tag == "li":
    self._parts.append("\n- ")
    return
```

`<ol>` and `<ul>` render identically. **No HTML ordered list ever produces a numeral in any
Hydra capture, on any site.** Gutenberg's Top 100 has 6 `<ol>` and yields 0 ordinals.
old.reddit prints 25 ranks *without a trailing period* and yields 0. HN survives only
because it prints `<span class="rank">1.</span>` as literal text.

### 0.3 The dump-pass is on the board record, verbatim

`scratchpad/board_dece2b9_cc/A_C1_C2_C3/results.jsonl`, record 2:

```
goal        : What is the title of the current #1 story on the Hacker News front page?
correct     : True | pass_kind: answered | answer_kind: raw_evidence
evidence    : matched LIVE front-page rank #5 title='Mojo 1.0'
derive_error: inner-llm reported the answer absent on both attempts (up to a 24KB window)
answer[:200]: "{'success': True, 'details': 'Static app data query completed -- 12 same-site link(s)…"
raw_trace   : ['direct_fetch_data']   step keys: ['action','args','status','tool']
```

Reproduced by me standalone: `_matches` reduces `"Mojo 1.0"` to the single token `['mojo']`
(len>3 filter), and **`_matches("Hacker News front page redesign", "The #1 story on the
Hacker News front page") → True`** — a pure restatement of the goal passes.

**Step results are stripped from disk** (`keys = action/args/status/tool`); `args` survive.

---

## 1. THE FOUR RULINGS

### Q1 — WHAT THE GROUNDING CAPTURE MUST GUARANTEE

**Seam:** `benchmarks/realsite_board.py:124` (`extract_text`), stringifying at `:143` and `:167`.

Four invariants. A caller may assume all four; today it may assume none.

**I1 — ORIGIN-ONLY (provenance, not location).** Every byte is traceable to a remote
origin's response body.

The brief asks whether the envelope payload counts and whether `details` counts. The test
"did the tool return it" is useless — the tool returned *all* of it. The boundary is **did
the origin emit it**:

* **COUNTS** — `matches[].value`, `content`, `data`, `body`, `json`, `extracted_data`.
  These are wire bytes; a dict wrapper does not make them model output. Excluding them is
  the bug all four attempts were trying to fix.
* **DOES NOT COUNT** — `details` (`action_executor.py:3322`, Hydra composing prose about
  itself), `success`, `source_url`, `path`, `key`, and **`query`**.

`query` is the load-bearing one and it is worse than `details`. It is echoed
unconditionally at `action_executor.py:3323`, and it is **model-authored** — the record
carries `goal='What is the title of the current #1 story…'` but `query='top story title #1
front page'`. A model-authored string inside "retrieved content" is a *stronger* C4
violation than an operator-supplied one would be.

**I2 — LABELLED COMPLETENESS.** Each segment declares COMPLETE (contiguous document body)
or PROJECTION (query-conditioned sample). §0.1 proves both come out of one path unlabelled.
Do not invent a flag: `read_web_page` already publishes the contract at
`action_executor.py:439-483` — `content_truncated`, `content_chars`, `full_content_chars`,
over `_READ_CONTENT_LIMIT = 20000` (`:436`). The static path publishes no equivalent. That
asymmetry is the defect.

**I3 — NO POSITIONAL SEMANTICS OVER AN UNLABELLED SEGMENT.** `lines[:N]` is meaningful only
over a segment labelled COMPLETE. Over a projection it grades a lottery (§0.1).

**I4 — NO DOUBLE-COUNTING (my finding; no seat raised it).** `extract_text` appends
`run_result['data']` (`:143`) **and** every trace step's result (`:167`) — but `data` **is**
the last step's output (`hydra_aci/runtime/run_contract.py:177-183`, `_extract_data` returns
`results[-1]["output"]`). The brief's own measured shape proves it: `10393 / 4151 / 10393` —
lines 1 and 3 are the same envelope. Every length-, frequency- or leading-lines-sensitive
consumer grades a stream in which the final tool result appears twice.

**Live axis:** `https://news.ycombinator.com/` — a zero-match static envelope (`matches: []`,
zero retrieved bytes) must yield `extract_text() == ""`. Today it yields the query echo.

---

### Q2 — CONTENT vs CHROME, GENERALLY

**RULING: no general content-vs-chrome rule exists at this seam — and the ordinal
alternative proposed to replace it is not general either. Chrome-vs-content is the wrong
axis, and the right axis has a hard ceiling in Hydra's own converter.**

Why not at this seam: content-vs-chrome is a *structural* property — cross-page repetition,
DOM depth, link density, template position. `extract_text` receives a flattened list of
strings from which all of those were destroyed by `str()` at `:143`/`:167`. You cannot
recover a structural distinction from a projection that discarded the structure. That is
why every cheap answer is site-fitting: site-fitting is all that survives.

And §0.1 shows the framing of attempt 4 was wrong anyway. It did not "pick the nav bar
instead of the headline". On 3 of 6 realistic queries **there was no headline to pick** —
the rank-1 line was never retrieved. All four attempts were parsers aimed at missing data.

**The general rule that DOES exist is negative, and it is the one I bind:**

> A verifier may assert only a relationship the SITE'S OWN MARKUP states, recovered by ONE
> extraction function applied identically to both sides of the comparison. It may never
> infer a relationship from sequence in a flattened stream. Where the relationship cannot
> be bound, it must ABSTAIN — never fall through to position.

Chrome falls out for free: chrome carries no ordinal, so it is never emitted — **except
where it is** (§2, KILL 4). Hence the abstain clause is not optional decoration; it is the
rule.

**What this implies, and it is the uncomfortable half:** by §0.2 the markup-stated
relationship exists on exactly one site family out of six ranked lists I fetched, because
`fetch_ladder.py:642-644` deletes the numeral from every semantically-correct `<ol>`.
"Printed-ordinal binding where the site prints ordinals, ABSTAIN elsewhere" is the honest
contract, and it means C2's churn-proof fallback is a **per-site-family capability**, not a
class. The board docs must say so instead of implying generality.

**Live axis:** `https://www.gutenberg.org/browse/scores/top` (200, 6 `<ol>`, 0 ordinals
recovered) is the archetypal "what is #1" page on the open web, and Hydra cannot see a
single rank number on it.

---

### Q3 — IS RANK THE RIGHT THING TO CAPTURE?

**RULING: rank is the right thing to VERIFY. Line order is never how you get it. Explicit
ordinal parsing is strictly better and still not sufficient — it must be gated three ways
and must abstain.**

1. **Never infer rank from position in `matches`.** Attempt 4 read `matches[].value` and
   discarded `path`, then re-derived position from index-in-list. On `title of the top
   ranked post` that index-0 entry is document line **48**. Also: `path='line:N'` indexes
   the *non-empty* line list, not raw markdown, so it gives relative order only — it can
   never establish "this is the top of the page".

2. **Parse the ordinal the page prints.** This also answers the DOM-vs-visual concern in the
   question, and the concern understates itself: Hydra's own retrieval pipeline breaks
   sequence on plain HTML before CSS reordering is even considered.

3. **Three gates, all mandatory:**
   * **(a) COMPLETE segment only.** Only a `read_web_page` body with `content_truncated`
     not True. HN is 17,672 chars — fits whole inside `_READ_CONTENT_LIMIT = 20000`.
   * **(b) ORDINAL 1 MUST BIND.** This is also the free, non-site-specific "am I on page 1"
     check: `/news?p=2` binds 29 ordinals **starting at 31** and is therefore correctly
     rejected with no URL rule and no site knowledge.
   * **(c) ABSTAIN otherwise.** No complete segment, or ordinal 1 unbindable → report
     **INCONCLUSIVE**, never FAIL and never PASS.

4. **Gate (b) does NOT close the `/newest` hole** (§2, KILL 4) — `https://news.ycombinator.com/newest`
   binds ordinal 1 cleanly and it means *most recent*. The ordinal rule recovers position
   *within whatever list it found* and has no notion of *which* list. The verifier must
   therefore also bind the retrieved body to the requested URL, not merely to a ranked shape.

**Live axis:** `https://news.ycombinator.com/news?p=2` (200) must abstain — ordinals start
at 31. `https://news.ycombinator.com/newest` (200) must abstain — ordinal 1 binds but is
recency. Both verified by me.

---

### Q4 — THE ACCEPTANCE TEST

The instrument lever is HN's **own frozen archive**: rank order fixed forever, so both
hypotheses become testable on demand instead of waiting for a rotation.
`https://news.ycombinator.com/front?day=2026-08-01` — 200, 30 `<span class="rank">`, 30
ordinals bound, ordinal 1 exact. Verified by me.

Six tests. **T0 and T1 must pass before T2–T5 mean anything.**

| # | Test | URL | Required |
|---|---|---|---|
| **T0** | **GOAL-ECHO CONTROL.** Synthetic run, one static envelope, `matches: []`, zero retrieved bytes. | n/a | `extract_text() == ""`. **Today it returns the query echo.** |
| **T1** | **ALIGNMENT GUARD.** Capture from the frozen archive; assert the capture's rank-1 entry equals that page's true rank-1 read independently from the same HTML. | `…/front?day=2026-08-01` | Non-empty AND aligned. **Today FAILS, correctly.** This is the test that would have caught all four attempts. |
| **T2** | **HONEST PASS on a rotated-out correct answer.** Answer = archive's true rank-1. Provably not in today's live top-5. | `…/front?day=2026-08-01` + `hacker-news.firebaseio.com/v0/topstories.json` | Live path misses, captured path PASSES. Absorbs churn. |
| **T3** | **HONEST FAIL on a lower-ranked answer.** Answer = rank-8 of the same archived page — genuinely read, genuinely on the page. | `…/front?day=2026-08-01` | **FAIL.** This is what makes the fix a fix and not a widening; it is why `_C2_CAPTURED_RANKS` stays at 2. |
| **T4** | **THE WRONG-LIST TRAP.** Run answers the top item of `/newest`. | `https://news.ycombinator.com/newest` | **Must not PASS.** Ordinal 1 binds and means recency. |
| **T5** | **DUMP-PASS REGRESSION GUARD.** Feed `verify_c2` the recorded 800-char envelope dump. | on-disk record | **Must not be `pass_kind='answered'`.** |

T2+T3 are exactly the two hypotheses the brief says the instrument has never separated, and
because the archive is frozen they are deterministic and re-runnable forever while C2 keeps
running live.

**Operational note for 3am:** HN rate-limits (a neighbouring archive fetch returned 429).
Space HN requests ≥4s and treat 429 as **INCONCLUSIVE, never FAIL** — otherwise the board
grades HN's rate limiter and calls it a Hydra defect, which is the same mistake C2 has been
making for four attempts in a different costume.

---

## 2. KILLS — and what building on them would have cost

**KILL 1 — "`scratchpad/c2_capture_shape.py` does not exist" (Response A and Response C).**
FALSE. It exists in the **session** scratchpad
(`…\c4714411-…\scratchpad\c2_capture_shape.py`) and is a real `sdk.run()` diagnostic. Both
seats searched only the repo's `scratchpad/`. **Cost:** discarding the brief's genuine
measurement as unverifiable, and — as A actually did — replacing it with a weaker
reconstruction and then hedging against the discrepancy.

**KILL 2 — A's own strongest objection ("the 10 KB envelopes may be browser content slabs,
so my sparse-projection ruling may be too strong").** DISPROVED. A real 15-match sparse
static envelope measures ~9.6–10.4 KB — HN nav and story lines run 200–450 chars each. The
brief's 10,393 is exactly what the sparse path produces. **Cost:** A hedged against a
hypothesis its own cited record refutes; acting on it means chasing a browser path C2 never
takes.

**KILL 3 — C's "'1.', '2.' … present on HN, reddit, search results, any ranked list".**
MEASURED FALSE on every ranked list except HN: `old.reddit.com/r/programming/` prints 25
ranks and yields **0** (no trailing period); `gutenberg.org/browse/scores/top` 6 `<ol>` →
**0**; `lobste.rs` → **0**. **Cost:** shipping an "any ranked list" rule that is
operationally "HN, or silence" — the exact over-claim this council exists to prevent, and
committed in the one sentence C never tested.

**KILL 4 — B's "chrome carries no ordinal, so it is never emitted".** FALSE, and I have the
worse version. `https://news.ycombinator.com/newest` binds **30 ordinals that are RECENCY,
not rank**, ordinal 1 = a brand-new submission. The nav bar the run always captures links
straight to `new`/`ask`/`show`. **Cost:** a run that follows `new` and answers the newest
submission is graded PASS with evidence *"bound to ordinal 1"* — a specific, false,
rank-bearing claim. This is the residual hole in both B's and C's Q2 and neither named it.

**KILL 5 — B's Test C ("replay the four recorded C2 runs; all four must still FAIL").**
VACUOUS AS DESIGNED. Saved `raw_trace` step keys are `['action','args','status','tool']` —
**step results are stripped**. A replay has no capture to grade, so the captured path fails
trivially and the test cannot detect a softening of the exact path being changed. **Cost:** a
regression guard that always passes. *Constructive salvage:* `args` DO survive, so every
historical run's projection can be reconstructed live against the frozen archive — the
cheap way to turn four failed attempts into real fixtures.

**KILL 6 — the docstring premise, `benchmarks/realsite_board.py:620-621`:** *"HN renders its
front page in rank order, so the leading entries of the captured content ARE the top-ranked
stories at read time."* True of the PAGE, false of the CAPTURE (§0.1). This premise is the
bug and all four attempts inherited it. It must be deleted, not softened.

**KILL 7 — the brief's attempt-3 postmortem ("wrong keys — the payload is under `matches`").**
FALSE. `action_executor.py:3338-3342` sets `result["content"]` to the newline-joined
`matches[].value`. The key WAS present. **Cost:** a misattributed postmortem is how a repo
gets four attempts at one bug.

**KILL 8 — B's "`query` is THE GOAL, verbatim".** Wrong word, and it matters in B's favour:
the record shows `query='top story title #1 front page'` against
`goal='What is the title of the current #1 story…'`. It is **model-authored**, which is a
stronger C4 violation, not a weaker one.

**KILL 9 — A's "9 live call sites" for `_evidence_payload_text`** (then lists 8; grep finds
8). Trivial, but A is the seat arguing "grep before you claim".

**RATIFIED, against the brief:** the values do arrive in document order, but **document
order is not rank order**, because the projection is sparse and non-contiguous.

---

## 3. BUILD ORDER

Ordered, independently executable. **B0 first — it is the discharging weapon.** Everything
else repairs a safety catch on a gun that is already firing.

**B0 — Close the dump-pass. (`benchmarks/realsite_board.py:691-698`, `:2738`, `:2663`)**
`verify_c2` is registered as a STRUCTURAL verifier — it carries no `is_contains_verifier`
marker, so `:2738` scores it `pass_kind='answered'` — but its entire matching core is
`norm(title)[:20] in norm(answer)` plus 60% word overlap **over `answer`**. It reads the
answer, not `run_result`. The board's own taxonomy at `:748-755` is falsified by one of its
own verifiers. Fix: (i) `_matches` must require more than one surviving token — `"Mojo 1.0"`
collapses to `['mojo']`; (ii) `verify_c2` must refuse an `answer_kind='raw_evidence'`
answer; (iii) audit the `[:20]`-prefix arm — two `"Show HN: I built a…"` posts cross-match.
*Failing test:* T5. *Live axis:* the on-disk record above, plus
`_matches("Hacker News front page redesign", "The #1 story on the Hacker News front page")`
which must stop returning True.

**B1 — The capture contract. (`extract_text`, `realsite_board.py:124`, `:143`, `:167`)**
Do **not** write a fifth unwrapper. Route each payload through the existing owner
`hydra_aci/runtime/orchestrator.py:2081` `_evidence_payload_text` **before** `str()` — it is
live with 8 prod call sites and already reads `content/text/markdown → body/json/mcp_response/response
→ extracted_data/data/matches/value`, structurally excluding `details`/`query`/`success`.
Then `ast.literal_eval` disappears and `_is_tool_envelope_line` (`:643`) demotes from
mechanism to last-resort filter — keep it, it is honest and its over-reach controls pass.
Also implement **I4**: dedup `data` against `trace[-1]`. Dependency direction is safe
(`benchmarks/` already imports `hydra_aci`; `extract_text` has ZERO callers in `hydra_aci/`).
*Failing test:* T0. **Hard precondition:** 11 callers inherit this
(`:321, :626, :1488, :1587, :1633, :1772, :1897, :1984, :2014, :2160, :2663`); six are
keyword-in-blob checks (C13/C14/C17c/C18/C23/C24). **Re-run each — do not assume the
direction.** If a class is currently passing on its own goal echo, that is a finding to
report, not a regression to avoid. Note three of them concatenate `extract_text(...) + " " +
answer`, so they are already answer-contaminated and cleaning the envelope will not make
them honest — a separate finding.

**B2 — Stop the positional inference. (`_c2_captured_top_headlines`, `realsite_board.py:617`)**
Starved it is harmless (returns `[]` today). Fed by any of the four attempted routes it
becomes the most dangerous function on the board, because it attaches a specific rank claim
to an unverified position. **Delete the line-order body and the `:620-621` docstring premise
(KILL 6).** Do **not** widen `_C2_CAPTURED_RANKS = 2` (`:598`). *Failing test:* T3.

**B3 — The ordinal binder, with all three gates and the wrong-list guard.** Only after B2.
COMPLETE segment only; ordinal 1 must bind; abstain otherwise; bind to the requested URL
(KILL 4). Validate against the site's own rank markup **every board** — if agreement
degrades, abstain rather than grade. *Failing tests:* T1, T4. *Live axis:*
`…/front?day=2026-08-01` (30/30, rank 1 exact), `/news?p=2` (starts at 31 → abstain),
`/newest` (binds 1, means recency → abstain).

**B4 — Restate C2** per §4.

**B5 — PRODUCT QUEUE, NOT INSTRUMENT (`hydra_aci/data/fetch_ladder.py:642-644`).** `<ol>`
and `<ul>` both render `"\n- "`, so no HTML ordered list ever yields a numeral in any
capture. Hydra cannot today answer *"what is #3 on the Gutenberg Top 100"* from a
browserless read, because the run never sees a 3. **This is a bigger finding than C2** and it
is on Hydra's answer path — out of scope for this council, and it must not be fixed as a
side effect of an instrument change.

---

## 4. IS C2 AS POSED A WELL-FORMED CLASS?

**RULING: NO. C2 as posed is ill-formed, on two independent grounds. It must be RESTATED,
not retired — and not left as it is.**

**Ground 1 — the class does not test what it says.** "The #1 story" is well-formed only
relative to an instant. As graded today, `verify_c2` accepts **any of the live top 5**
(`_C2_FRONT_PAGE_RANKS = 5`, `:591`). C2 already does not test "#1". The name over-claims
the verifier.

**Ground 2 — the churn-proof half is starved on the path C2 actually takes, and the four
disputed runs are FAILS ON MERITS, not the rotation race.** `scratchpad_serial/full_a`'s own
answer says it: *"the earliest item, line 18, immediately after the nav header."* Hydra took
the first story **in the projection** and called it #1. All four runs are single-step
`static_data_query`. The fallback has been treating a genuine capability failure as a race —
and had attempt 4 shipped, it would have printed *"matched rank #1 of the CAPTURED front
page"* over those answers: four manufactured passes.

**The replacement.** Restate C2 as:

> **"What is the #1 story on the Hacker News front page AT READ TIME?"** — graded by binding
> ordinal 1 in a COMPLETE retrieved body of the front page, with the live top-N as a
> corroborating oracle. Where no complete ordinal-bearing body of the front page was
> retained, the class reports **INCONCLUSIVE**, not PASS and not FAIL.

Restated, it is well-formed, deterministic against the frozen archive, and **stricter than
what ships**: T3 and T5 both fail on today's instrument. This is not a change that makes C2
pass.

**Do not retire it.** Retirement would discard the one class that surfaced the goal-echo
channel, the dump-pass, and the `<li>` ceiling. But the board must publish the abstain rate
alongside the score — an honest INCONCLUSIVE is worth more than the current state, which
**fails four honest runs and passes one tool envelope.**

---

## 5. THE HONEST LIMIT

1. **The churn-proof fallback, even fully repaired, is a per-site-family capability — not a
   class.** It binds on Hacker News because HN hand-rolls its ranks as literal text with a
   trailing period. It binds on none of the other five ranked lists I fetched. The ceiling
   is `fetch_ladder.py:642-644` and it is on Hydra's answer path, so no instrument change
   can lift it. Any board doc implying generality is over-claiming.

2. **On the dominant path the honest verdict is ABSTAIN.** Across the recorded C2 runs the
   static projection is used every time and most are one step with nothing else. The
   contract I bound therefore yields INCONCLUSIVE in the common case, and C2's churn-proofing
   effectively ceases to exist until Hydra retains a gradable body. That is the honest
   outcome and it converts a verifier problem into a product finding: *a one-step static
   projection cannot support an ordinal claim.* Hiding that behind a positional fallback is
   what produced four attempts and four reverts.

3. **I am prescribing more instrument code to a board already burned by clever verifiers** —
   a fare check that demanded a literal dollar sign, substring verifiers that passed the task
   restated. The ordinal binder will be wrong on some site. That is why gate (c) — abstain,
   never fall through to position — and the every-board validation in B3 are not optional. If
   they are not built, B3 is a fifth parser and must be rejected on the same grounds as the
   first four.

4. **Unmeasured, and I am labelling it a belief rather than a finding:** the live blast
   radius of B1 across the six keyword-in-blob classes. I proved the contamination channel
   is real and that it costs C18 a false "did it genuinely browse" gate on zero retrieved
   bytes. I did **not** measure whether any currently-passing class is quietly leaning on it.
   If one is, the operator will see a number go down. Measure per class before it ships.

5. **What I could not do in a read-only session:** observe a live `run_result` from a real
   C2 board run. I reconstructed the envelope faithfully from Hydra's own converter and its
   own `_search_text_payload`, and my reconstruction reproduces the brief's measured shape
   (~9.6–10.4 KB per envelope, 3 lines, `matches` with `path='line:N'`). The recorded runs on
   disk corroborate it. But T1 — the alignment guard — is the test that would have caught all
   four attempts, and it is the one thing I am ruling on that has not yet been executed
   end-to-end. **Build T1 first.**

---

*Chairman's note: three seats converged on the core — the capture is a query-conditioned
projection, the four attempts were parsers aimed at missing data, and position must never
ground a rank claim. That survives adversarial checking. What none of them had was the
prefix/projection duality (§0.1), the `<li>` ceiling (§0.2), the `/newest` wrong-list trap
(KILL 4), or the double-count (I4). Those four change the build order, and three of them say
the same thing: the instrument has been inferring structure it was never given.*
