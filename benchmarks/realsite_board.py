"""Live real-site board: the 28-class acceptance matrix for Hydra ACI.

This is the INSTRUMENT behind every board number we quote, so it lives in the repo
rather than a session scratchpad -- it had accumulated ~270 lines of measurement
fixes in temp storage, where a cleanup would have silently destroyed them.

Drives C1-C25 against real public websites with an INDEPENDENT verifier per class.
Read `genuine_pass` from summary.json, never `correct`: `correct` also counts
`dump_grep` (a verifier needle matched inside a raw page dump -- proves retrieval,
not task completion). Also read `derive_failed_classes` before comparing against a
prior board -- it names any class whose SCORE, not whose run, is suspect.
`harness_vision_pass` is C22 alone: the harness's own Gemini call on its own
screenshot with `sdk.run` never involved, so it is never part of `genuine_pass`.
(The `policy_refusal` kind is retired: it existed only for a C23 that scored a
robots refusal, and C23 now scores real LinkedIn retrieval instead.)

    python benchmarks/realsite_board.py --out /tmp/board            # full board, k=3
    python benchmarks/realsite_board.py --out /tmp/b --only C6,C19  # subset
    python benchmarks/realsite_board.py --out /tmp/b --max-wall 300 # cap per class
    python benchmarks/realsite_board.py --out /tmp/b --runs 1       # historical k=1

`genuine_pass` is pass@1 (the first sample) whatever k is; read it WITH the
spread `genuine_pass_floor` .. `genuine_pass_at_k` and `class_spread` -- the gap
is the variance a single sample would have attributed to code (noise floor +/-3).

Driver: set HYDRA_LLM_PROVIDER=claude-code for the keyless CLI driver (no API key),
or point it at any configured provider.

OPERATIONAL RULES, each learned the hard way:
  * Run as FOREGROUND chunks. A ~1h background run is silently killed (observed
    dying at 2/28). Size chunks by the --max-wall CAP, not by observed wall times.
  * Never run two boards, or a board and a test suite, concurrently -- browser
    launch starves and manufactures failures that look like defects.
  * GitHub allows 60 unauthenticated req/hour and C1+C3+C14 exhaust it between
    them; their verifiers then 403 and mis-score a CORRECT answer as a failure
    (tagged `unscored_verifier_blocked`). Run them alone; don't re-probe between
    boards.
  * `max_wall_applied` and `max_evasion` are recorded per run so a capped or
    differently-configured board is never silently compared against another.
"""
from __future__ import annotations

import argparse
import asyncio
import ast
import json
import os
import re
from decimal import Decimal, InvalidOperation
import urllib.parse
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

# Invoked as a SCRIPT, python puts benchmarks/ on sys.path -- not the repo root --
# so `import hydra_aci` fails with "No module named 'hydra_aci'" and every class is
# recorded as "driver crash". Put the repo root first so both
# `python benchmarks/realsite_board.py` and `python -m benchmarks.realsite_board`
# work from any cwd.
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# Imported AFTER the sys.path bootstrap above, deliberately: the bootstrap is what
# makes `hydra_aci` importable when this runs as a script.
import httpx  # noqa: E402

from hydra_aci import llm_policy  # noqa: E402
from hydra_aci.verifier import TRACE_SUCCESS_STATUSES  # noqa: E402

def _current_git_sha() -> str:
    """Stamp the ACTUAL HEAD of the hydra_aci checkout under test, so board
    results never misreport the commit (a hardcoded constant silently went
    stale, stamping 19babb1 while the tree was at a much later commit)."""
    import subprocess
    # Resolve against the SAME repo the driver imports hydra_aci from.
    try:
        import hydra_aci
        repo = str(Path(hydra_aci.__file__).resolve().parents[1])
    except Exception:
        # Fall back to this file's own repo root.
        repo = str(Path(__file__).resolve().parents[1])
    for cwd in (repo, None):
        try:
            out = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=cwd, capture_output=True, text=True, timeout=5,
            )
            sha = (out.stdout or "").strip()
            if sha:
                return sha
        except Exception:
            pass
    return "unknown"


GIT_SHA = _current_git_sha()

# Conservative token->USD estimate for Kimi-K2.7-Code (Azure Foundry). No
# official published rate was provided; using a deliberately generous
# (cost-overestimating) blended rate so the hard budget stop triggers EARLY
# rather than risking real overspend.
KIMI_USD_PER_MTOK = 20.0
GEMINI_USD_PER_MTOK = 5.0

# Classes that genuinely face anti-bot defences and therefore warrant camoufox's
# maximum-engine-level evasion, at the cost of ~15s extra launch and no CDP compile.
# Every other class runs the product's own adaptive engine choice.
_MAX_EVASION_CLASSES = {"C17b", "C18"}

RESULTS: List[Dict[str, Any]] = []


def now_ms() -> float:
    return time.time()


def step_trace_from_run(run_result: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], float]:
    trace = run_result.get("trace") or []
    out = []
    for entry in trace if isinstance(trace, list) else []:
        if not isinstance(entry, dict):
            continue
        action = str(entry.get("action") or entry.get("tool") or "?")
        target_resolved = bool(entry.get("target") or entry.get("tool") or entry.get("session_id"))
        succeeded = entry.get("success")
        succeeded = True if succeeded is None else bool(succeeded)
        out.append({"action": action, "target_resolved": target_resolved, "succeeded": succeeded})
    rate = (sum(1 for s in out if s["succeeded"]) / len(out)) if out else 0.0
    return out, round(rate, 3)


def _step_succeeded(step: Any) -> bool:
    """Did this trace step succeed, in EITHER of the loop's success vocabularies?

    The executor stamps a browser action `status: success`; the loop stamps a
    browserless read `status: completed` (orchestrator.py 5171/5291/5414/5782/6590).
    The archive gate hit this split first (08dfbbe) and `hydra_aci.verifier`
    now names the canonical set, so the board reads that set rather than a
    second copy. Found live on C23 (2026-09-02): five successful reads of
    LinkedIn's guest jobs API counted as `ok_browser_steps=0`, and a correct,
    page-grounded answer was scored as model knowledge.
    """
    if not isinstance(step, dict):
        return False
    if step.get("success") is False:
        return False
    if step.get("success") is True:
        return True
    return str(step.get("status", "")).lower() in TRACE_SUCCESS_STATUSES


def _step_kind(step: Any) -> str:
    """What KIND of step this was: its `action`, or else its `tool`.

    A browser action carries both (`tool: click_add_to_cart`, `action: click`)
    and the action is the kind. A browserless read carries only the tool
    (`tool: read_web_page`, no action), so a verifier keyed on `action` alone
    could never see one even when its accepted set names `read_web_page`.
    """
    if not isinstance(step, dict):
        return ""
    return str(step.get("action") or step.get("tool") or "").lower()


def extract_text(run_result: Dict[str, Any]) -> str:
    """Best-effort flatten of a run_result's ACTUALLY-RETRIEVED content into text.

    Deliberately EXCLUDES run_result['answer'] -- that is Hydra's own derived
    answer, which (per the C4 finding) can be LLM-synthesized even when the
    structured queries returned nothing, so counting it as "retrieved content"
    would let a synthesized answer re-validate itself. We flatten only the raw
    RETRIEVED payloads: the structured ``data`` blob and each step's
    result/output/content, from BOTH the `trace` and the `results` collections.

    Both, because they carry different things. Captured from a real browserless
    run (2026-09-02, linkedin.com/jobs, 10 steps): a read's trace step is
    ``{"tool": "read_web_page", "status": "completed", "args": {...}}`` -- no
    content at all -- while its retrieved text (8-20K chars) sits in
    ``results[i]["content"]``. This function used to read `trace` and fall back
    to `results` only when the trace was EMPTY, so for every run that took a
    step, browserless content was invisible to grounding. `derive_answer` reads
    the union through `extract_source_payloads`, so the board derived an answer
    from text it then refused to ground ("model knowledge, not a pass") -- C23
    k=3 scored 0/3 on main for an answer the probe showed was listing #1.

    A browser action's payload is recorded on its trace step AND echoed in
    results, so payloads are de-duplicated by (length, head, tail) rather than
    joined twice. The full payloads are kept (60K/40K caps): the prior 6000/3000
    top-slices made a long page's retrieved fare invisible to the verifier."""
    parts: List[str] = []
    seen: set = set()
    data = run_result.get("data")
    if data is not None:
        parts.append(str(data)[:60000])
    for collection_key in ("trace", "results"):
        collection = run_result.get(collection_key) or []
        for step in collection if isinstance(collection, list) else []:
            if not isinstance(step, dict):
                continue
            out = step.get("result")
            if out is None:
                out = step.get("output")
            if out is None:
                # `content` is where read_web_page stores its retrieved text --
                # those entries carry no 'result' and no 'output' at all.
                out = step.get("content")
            if out is None:
                continue
            rendered = _retrieved_text(out)
            if not rendered:
                continue
            key = (len(rendered), rendered[:200], rendered[-200:])
            if key in seen:
                continue
            seen.add(key)
            parts.append(rendered[:40000])
    return "\n".join(parts)


def _retrieved_text(payload: Any) -> str:
    """The RETRIEVED bytes in one step's result -- never Hydra's prose about it.

    COUNCIL RULING B1. `str(payload)` put the whole envelope repr into the
    grounding stream. The retrieved content is in there (as a substring of the
    repr, which is why most greps still worked) but so are two MODEL-SIDE
    fields, in a stream whose entire purpose is to be model-INDEPENDENT:

      * `details` -- prose Hydra composes about its own action ("Static app data
        query completed -- 12 same-site link(s) available if the answer is not
        here; read the best match with read_web_page")
      * `query`   -- the model's own words, echoed back

    Grounding an answer on either is self-validation, the same defect that made
    `extract_text` exclude `run_result['answer']` in the first place (C4).

    REUSES THE EXISTING OWNER rather than adding a fifth bespoke unwrapper --
    four were written for this and all four were reverted.
    `hydra_aci/runtime/orchestrator.py:2081` `_evidence_payload_text` has 8
    production call sites and already reads exactly the fields
    `TraceVerifier._evidence_for_entry` counts as deterministic evidence:
    `content/text/markdown -> body/json/mcp_response/response ->
    extracted_data/data/matches/value`. It never touches `details`, `query` or
    `success`.

    A payload carrying no retrieved bytes at all (a click, a navigate) yields ""
    and contributes NOTHING, rather than donating `{'success': True, 'details':
    'Clicked ...'}` to a stream that verifiers grep for answers.
    """
    from hydra_aci.runtime.orchestrator import _evidence_payload_text

    return _evidence_payload_text(payload) or ""


def extract_source_payloads(run_result: Dict[str, Any]) -> List[str]:
    """The retrieved payloads as SEPARATE per-source strings, longest first.

    ``extract_text`` joins everything into one blob, and ``derive_answer`` then took
    a flat ``findings[:12000]`` head-slice. For a MULTI-SOURCE goal that guarantees
    only the first source survives the window: C6 needs python.org's version AND
    Wikipedia's 1991, and whichever payload happened to come first filled the whole
    12KB -- so the class could pass only by accident of ordering. (Trying to fix that
    by re-ordering / union-ing sources inside extract_text instead broke C9, which is
    single-source and needs its full window.)

    Keeping the payloads separate lets the window be built per source, so every
    source is represented regardless of size or order. Union of BOTH `trace` and
    `results` here is safe -- unlike in extract_text -- because the caller budgets a
    slice per payload rather than concatenating them all.
    """
    payloads: List[str] = []
    seen: set = set()
    data = run_result.get("data")
    if data is not None:
        text = str(data)[:60000]
        if text.strip():
            payloads.append(text)
            seen.add(text[:200])
    for collection_key in ("trace", "results"):
        collection = run_result.get(collection_key) or []
        for step in collection if isinstance(collection, list) else []:
            if not isinstance(step, dict):
                continue
            out = step.get("result")
            if out is None:
                out = step.get("output")
            if out is None:
                out = step.get("content")
            if out is None:
                continue
            # SAME RULE AS `extract_text` (B1, ba607c6), applied to the sibling it
            # missed. This is the function `build_findings_window` consumes, so
            # while B1 cleaned the path VERIFIERS read, the path the SYNTHESIZER
            # reads kept carrying envelopes.
            #
            # MEASURED on C20 (quotes.toscrape.com/js), two runs of one goal:
            #   run A  window 1845 chars, contains "Einstein" and "Rowling"
            #   run B  window head = {'success': False, 'error': "Browser action
            #          'semantic_extract' requires an active page"}
            # In run B the synthesizer was handed an ERROR ENVELOPE as its
            # findings, correctly reported the answer absent, and the class
            # scored raw_evidence -> fail. "The tool failed" is not retrieved
            # content and is not evidence about the page.
            text = _retrieved_text(out)[:40000]
            # De-dupe by head: trace and results often carry the SAME payload
            # object, and double-counting it would re-create the window flooding
            # that regressed C9.
            key = text[:200]
            if not text.strip() or key in seen:
                continue
            seen.add(key)
            payloads.append(text)
    payloads.sort(key=len, reverse=True)
    return payloads


def _relevant_slice(payload: str, budget: int, question: str) -> str:
    """*budget* chars of *payload*, chosen for RELEVANCE when it does not fit.

    A HEAD SLICE LOSES A TAIL ANSWER. MEASURED at 49c8920: C19, C20 and C21 each
    reported "inner-llm reported the answer absent on both attempts (up to a 24KB
    window)" while C20's own verifier, reading the SAME run, found "states the
    count and names albert einstein". The answer was retrieved; the synthesizer
    never saw it. The board's own comment names the cost -- such a failure
    "silently rewrites a genuine `answered` pass into `dump_grep`" -- so the
    instrument UNDERSTATES capability on a long page.

    Raising the budget again would only move the cliff: 24KB was itself added
    after live C19 hit this once already. The SHAPE is wrong, not the number.

    Same idea `_static_data_query` already applies above its render window --
    score lines against the query so the answering line is surfaced INTO the
    window instead of truncated away. Deterministic; no model.

    THE HEAD IS ALWAYS KEPT (half the budget). A page's opening lines carry the
    title and lede that make the rest interpretable, and dropping them to fit
    keyword matches reads worse to the synthesizer than a plain head slice.
    """
    if len(payload) <= budget:
        return payload
    terms = {t for t in re.findall(r"[a-z0-9]+", (question or "").lower()) if len(t) > 3}
    if not terms:
        # No hint: behave exactly as before, so every existing caller is unchanged.
        return payload[:budget]
    head_budget = budget // 2
    head = payload[:head_budget]
    scored = []
    for idx, line in enumerate(payload[head_budget:].splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        hits = sum(1 for t in terms if t in stripped.lower())
        if hits:
            scored.append((hits, -len(stripped), idx, stripped))
    if not scored:
        return payload[:budget]
    scored.sort(reverse=True)
    marker = "\n[... relevance-selected from the rest of this page ...]\n"
    room = budget - len(head) - len(marker)
    picked, used = [], 0
    for hits, _neglen, idx, line in scored:
        if used + len(line) + 1 > room:
            continue
        picked.append((idx, line))
        used += len(line) + 1
    if not picked:
        return payload[:budget]
    # Restored to DOCUMENT ORDER so the synthesizer reads a passage, not a
    # relevance ranking.
    picked.sort()
    return head + marker + "\n".join(line for _idx, line in picked)


def build_findings_window(
    payloads: List[str], budget: int = 12000, question: str = ""
) -> str:
    """Fill *budget* chars from EVERY payload rather than head-slicing one.

    Each source gets an equal share; any share a short payload does not use is
    redistributed to the longer ones, so a single-source run still gets the whole
    budget (C9's behaviour is unchanged) while a two-source run carries both facts
    (C6). Deterministic -- no model involved.

    An OVER-BUDGET payload is relevance-selected rather than head-sliced, see
    `_relevant_slice`. `question` is an optional hint; without it the old head
    slice is used unchanged.
    """
    live = [p for p in payloads if p.strip()]
    if not live:
        return ""
    if len(live) == 1:
        return _relevant_slice(live[0], budget, question)
    remaining, chunks = budget, []
    # Shortest first: a small payload takes only what it needs and frees the rest.
    for i, payload in enumerate(sorted(live, key=len)):
        share = remaining // (len(live) - i)
        chunks.append(_relevant_slice(payload, share, question))
        remaining -= min(len(payload), share)
    return "\n\n---\n\n".join(chunks)


# Why a module slot rather than a return value: `derive_answer` returns a fixed
# (answer, kind) tuple consumed at two call sites, and this is diagnostic only.
# `raw_evidence` has THREE causes and the tuple names none of them -- the previous
# commit attributed a live C19 demotion to the caller's timeout swallow, but
# `derive_error` came back empty on re-probe, so it was really one of these. The
# comment above claims this call is "NOT flaky", measured 3/3 on a single prompt;
# recording the cause makes that self-verifying instead of assumed.
# ponytail: one slot, valid because the board runs classes strictly sequentially
# (`for spec in tasks: await run_one(spec)`); needs a per-task key if that changes.
_LAST_DERIVE_NOTE = ""


def _note_derive(reason: str) -> None:
    global _LAST_DERIVE_NOTE
    _LAST_DERIVE_NOTE = reason[:200]


def _salvage_partial_run(sdk: Any) -> Dict[str, Any]:
    """Recover progress from a HARD-TIMED-OUT run instead of recording zeros.

    `run_one` wraps `sdk.run(...)` in `wait_for(..., timeout=spec.timeout_s + 90)`. On
    TimeoutError `run_result` stayed `{}`, so the class recorded steps=0, trace=[],
    browser_launched=None regardless of what actually happened -- live C17d ran ELEVEN
    steps in one run and recorded 0 in another hard-killed at 390s, and the two records
    were indistinguishable.

    The agent loop now publishes its progress-so-far into the kernel session under
    `orchestrator.LOOP_PROGRESS_KEY`, and the cancellation does not destroy the sdk, so
    there is finally something to read. Invents nothing: a run that published no steps
    still yields an empty trace. Never raises -- salvage must not turn a timeout into a
    crash.
    """
    try:
        from hydra_aci.runtime.orchestrator import LOOP_PROGRESS_KEY

        sessions = getattr(getattr(sdk, "kernel", None), "sessions", None) or {}
        best: List[Dict[str, Any]] = []
        for sess in sessions.values():
            if not isinstance(sess, dict):
                continue
            prog = sess.get(LOOP_PROGRESS_KEY)
            if isinstance(prog, list) and len(prog) > len(best):
                best = prog
        if not best:
            return {}
        return {
            "status": "timeout",
            "trace": list(best),
            "results": list(best),
            "browser_launched": True,
        }
    except Exception:  # noqa: BLE001 - salvage must never crash the harness
        return {}


async def derive_answer(sdk: Any, question: str, run_result: Dict[str, Any]) -> Tuple[str, str]:
    """Derive the final answer STRICTLY from what the run actually retrieved.

    ANTI-FABRICATION (integrity): the old version asked the LLM for "the single
    best final answer" even when the run captured NOTHING, so on a blocked/empty
    run (wine.com 403, GitHub signup 403) the model happily invented a plausible
    answer from its own knowledge and a contains(...) verifier accepted the
    fabrication as a pass. Now: if the run captured no real content, return no
    answer; and the LLM is told to answer ONLY from the findings and to say
    'NO ANSWER FOUND' if they don't contain it -- so a class only "passes" on
    site-derived evidence, never on model knowledge.

    Returns ``(answer, kind)`` where kind is one of:
      "synthesized"  -- a real answer sentence was produced from the findings
      "raw_evidence" -- synthesis failed; the caller gets the raw retrieved
                        window instead. A contains-verifier greps this and can
                        PASS on a page dump that is not an answer at all (live
                        C21: the WolframAlpha page dump matched "3" and "x").
                        Callers MUST NOT count these as capability passes.
      "none"         -- the run retrieved nothing; no answer, no fabrication.
    Distinguishing the middle case is what stops the instrument from scoring a
    dump as an answer while still keeping the grounding check deterministic."""
    from hydra_aci import llm_policy
    _note_derive("")  # stale note from the previous class must never be reported
    findings = extract_text(run_result)
    # No real browsed/extracted content -> do NOT fabricate.
    if not findings or len(findings.strip()) < 40:
        return "", "none"
    # The PASS GATE is grounding: the class verifier's contains-check must find
    # the needle in genuinely-retrieved content (findings still EXCLUDES Hydra's
    # own answer, so a fabricated answer never self-validates). The LLM call
    # below only produces a CLEAN display answer; the window matches Hydra's own
    # 12KB render window, so a render-window answer is present. When that
    # extraction is empty/unavailable (the second-LLM call is unreliable for
    # prose on some endpoints), FALL BACK to the retrieved content itself so the
    # verifier still tests the needle against real evidence -- never returning ""
    # on a run that DID retrieve content was the false-negative bug.
    # Per-source window, not a flat head-slice. `findings[:12000]` gave the whole
    # budget to whichever payload came first, so a MULTI-source goal could only pass
    # by accident of ordering -- C6 needs python.org's version AND Wikipedia's 1991.
    # Every source now gets a share, with unused share redistributed, so a
    # single-source run (C9) still sees its full 12KB and behaves exactly as before.
    # Retry ONCE with a bigger window when the first attempt reports the answer
    # absent. The verifier greps the FULL findings while the synthesizer only sees
    # this window, so a needle deeper than its source's share made a class report
    # correct=True AND dump_grep simultaneously -- an inconsistency introduced when
    # build_findings_window bounded the synthesizer but not the verifier (live C19:
    # required=['upc','poetry'] found=['upc','poetry'], yet answer_kind=raw_evidence).
    #
    # Measured first: the synthesis call is NOT flaky and NOT timing out -- at a real
    # 12,280-char prompt it returns in 8.0-8.9s, non-empty, 3/3. So the failure is
    # genuinely "not in the window", which a larger window fixes. 24KB costs a few
    # more seconds and only ever runs on the failing path.
    payloads = extract_source_payloads(run_result)
    txt = ""
    for budget in (12000, 24000):
        window = build_findings_window(payloads, budget=budget, question=question) or findings[:budget]
        prompt = (
            "Answer the question STRICTLY from the agent's findings below. Do NOT use "
            "any outside/prior knowledge. If the findings do not actually contain the "
            "answer, reply EXACTLY: NO ANSWER FOUND.\n"
            f"Question: {question}\n\nAgent findings:\n{window}\n\n"
            "Final answer (drawn only from the findings above):"
        )
        try:
            txt = (await llm_policy.async_call_llm(
                prompt, vault=getattr(sdk, "vault", None)) or "").strip()
        except Exception as exc:  # noqa: BLE001 - reason recorded below, not swallowed
            _note_derive(f"inner-llm raised {type(exc).__name__}: {exc}")
            txt = ""
        if txt and "no answer found" not in txt.lower():
            return txt, "synthesized"
        # The second pass used to be skipped whenever the findings already fit the
        # current window -- "a bigger window cannot contain more than we already
        # showed it". True, and beside the point: NO ANSWER FOUND has two causes and
        # only one of them is about the window. The other is the model
        # false-negativing on evidence that does contain the answer, and when the
        # findings are already complete the second pass rebuilds an IDENTICAL window,
        # so it is exactly the re-ask that recovers it. No new mechanism -- the retry
        # loop already existed, it just declined to run in the case that needed it.
        #
        # Measured, not assumed: 10 calls with a 12,142-char prompt whose answer was
        # literally present returned ok=9 / NO ANSWER FOUND=1 / EMPTY=0 -- ~10%,
        # median 8.4s. That is not a lost sentence, it demotes a whole class:
        # `raw_evidence` scores as `dump_grep` and drops out of `genuine_pass`. Short
        # structured answers took the whole hit, since their findings always fit the
        # first window (live C5, a lone timestamp: `dump_grep` on board_A,
        # `answered` on re-probe, no code change in between). One re-ask takes it to
        # ~1%; across 28 classes that is ~3 classes of pure scoring noise removed.
        #
        # Cost is bounded and only on the failing path: at most one extra ~8s call,
        # and a class that keeps reporting the answer absent still ends in
        # `raw_evidence` -- the retry must never manufacture a pass.
    # LLM extraction failed/empty -> hand the verifier the retrieved evidence
    # (bounded to Hydra's render window, which is where the answer it used lives)
    # so grounding is checked deterministically, not gated on the flaky re-call.
    # Tagged "raw_evidence": the verifier may still find its needle here, but a
    # hit proves only that the site was RETRIEVED, not that the goal was
    # answered -- the caller downgrades such a pass out of the genuine count.
    if not _LAST_DERIVE_NOTE:
        # Distinguish the two remaining sub-cases. Only the second is legitimate
        # scoring -- an empty reply is the instrument failing to produce, whereas
        # NO ANSWER FOUND is the model correctly reporting the answer is absent from
        # even the 24KB window.
        _note_derive(
            "inner-llm returned an empty reply on every attempt (instrument, not the run)"
            if not txt else
            # Two independent attempts now, so at the measured ~10% single-call
            # false-negative rate this is ~1% likely to be the instrument. That is
            # what makes it reportable as genuine answer-absent rather than noise.
            "inner-llm reported the answer absent on both attempts (up to a 24KB window)"
        )
    return window, "raw_evidence"


@dataclass
class TaskSpec:
    n: str
    category: str
    target: Optional[str]
    goal: str
    max_steps: int = 10
    expect_browser: Optional[bool] = None  # True/False expectation, None = no assertion
    verifier: Optional[Callable[[Any, Dict[str, Any], str], "asyncio.Future"]] = None
    timeout_s: float = 240.0
    notes: str = ""


#: Compact answer kept for reading a results file at a glance.
_ANSWER_COMPACT_MAX = 800
#: Bound on the re-verifiable copy. Generous, because the point is that the
#: verifier's own input survives into the artifact; still bounded so a runaway
#: dump cannot balloon a results file.
_ANSWER_FULL_MAX = 40_000


def _attach_answer(result: Dict[str, Any], answer: str) -> None:
    """Record the answer so the recorded VERDICT can be re-checked from the file.

    Verifiers read the whole answer, but the artifact stored only the first 800
    chars -- so when the deciding phrase sat past that (live: C12's
    `inverted_direction=True`), the evidence for the score was missing from the
    file that reported the score. Same reasoning as the `raw_trace` copy below:
    persist what the verifier actually consumed. The second copy is written only
    when truncation would otherwise lose something.
    """
    answer = answer or ""
    result["answer"] = answer[:_ANSWER_COMPACT_MAX]
    if len(answer) > _ANSWER_COMPACT_MAX:
        result["answer_full"] = answer[:_ANSWER_FULL_MAX]


def _reach_blocked_evidence(kind: str, detail: str) -> str:
    """Evidence for a class an anti-bot wall stopped.

    These strings used to read "Ratified honest terminal". The design rule is now
    explicit -- **a wall is a DEFECT WITH A PATH, never an honest terminal** --
    and an outside board reader flagged the contradiction: the memo says defect
    while the board's own evidence said ratified terminal, so the number meant
    two different things depending which class you read.

    The SCORE never changed; all three callers already return not-a-pass. What
    was wrong is that "ratified" and "terminal" both say *this is settled, stop
    looking* -- and that framing is what kept C11/C17b/C18 carved out of the work
    queue for six days. When the re-measurement finally ran it found a LADDER BUG
    hiding behind the assumed IP wall: `_from_reader_proxy` was serving the
    proxy's own empty "I got nothing" envelope as page content, so the browser
    rung never ran at all.

    So the wording now says the class is OPEN, while keeping the two things that
    made the old string useful: which wall it was, and what was still out of
    reach.
    """
    return (
        f"OPEN REACH DEFECT ({kind}): {detail}. This is NOT a pass. A wall is a "
        f"defect with a path -- session reuse, a different route, or the site's "
        f"own API -- never an accepted end state, so this class stays in the work "
        f"queue rather than being written off."
    )


#: A class the DRIVER never answered for -- neither a pass nor a capability
#: failure, the same standing `unscored_verifier_blocked` gives a class whose
#: ground-truth fetch was blocked.
_DRIVER_ABSENT_KIND = "unscored_driver_absent"


def _run_had_no_driver(run_result: Any) -> bool:
    """True when a finished run shows the driver was never consulted.

    MEASURED on an independent board run at `da32ada`, class C26:

        steps=0   wall=17.0s   tok=0   browser=True   trace=[]

    **Zero tokens.** A browser launched and the run ended before a single LLM
    turn. That was scored as a plain capability `fail`, and a careful reader then
    attributed it to `7416c96` (wait for server work) and `82c210f` (verify a
    download by its bytes) -- an impossible attribution, and the zero-token fact
    is exactly what disproves it: both live inside `ActionExecutor.execute`, the
    tool dispatch, which cannot run until the driver has proposed a call.

    This project has been bitten twice before -- a whole board voided when
    `llm_policy` latched off the persistent claude-code session and spawned a CLI
    per decision, and a `steps=0, trace=[]` class that had been cancelled
    mid-work. The rule from both is "never score a 0-step class from a degraded
    run", and nothing enforced it, so the score silently absorbed harness faults
    and pointed blame at innocent commits.

    `_require_a_driver()` checks once, before the board starts; it cannot see a
    driver that dies on class 26 of 29.

    Deliberately narrow -- it must fire ONLY on positive evidence of a dead
    driver. Steps taken, or any token spent either way, means the driver was
    there however badly the class then went; a malformed record proves nothing
    and is left alone. Absence of evidence is not evidence.
    """
    if not isinstance(run_result, dict):
        return False
    if run_result.get("trace"):
        return False
    for key in ("completion_tokens", "prompt_tokens"):
        try:
            if int(run_result.get(key) or 0) > 0:
                return False
        except (TypeError, ValueError):
            return False
    return "completion_tokens" in run_result or "prompt_tokens" in run_result


#: Where each driver's model id is pinned, if the operator pinned one. Mirrors
#: the env names `llm_policy` reads; the DEFAULT is deliberately not copied here
#: (a copied literal goes stale silently) -- an unpinned run stamps the model the
#: last LLM call actually reported instead.
_DRIVER_MODEL_ENV = {
    "gemini": ("HYDRA_GEMINI_MODEL",),
    "openai": ("HYDRA_OPENAI_MODEL", "HYDRA_LLM_MODEL"),
    "claude-code": ("HYDRA_CLAUDE_MODEL",),
    "codex": ("HYDRA_CODEX_MODEL",),
    "anthropic": (),
}


def driver_stamp() -> Dict[str, Optional[str]]:
    """{provider, model} of the driver this process is configured to run with.

    A driver mismatch alone once fabricated ~11 phantom regressions (keyless
    claude-code 14/29 vs a Gemini-key 23/29 at the same HEAD), and the only way
    to tell the two files apart was to infer it from `kimi_est_usd`. Stamped on
    every row by `mk_result` and folded into the summary's `driver` comparability
    stamp, so the compare path can refuse instead of a reader having to notice.

    `model` is the operator's pin when there is one, else the id the most recent
    LLM call reported, else "default" -- meaning "no call has run yet", never a
    guess at what the default is.
    """
    provider = llm_policy._configured_provider()
    if provider is None:
        return {"provider": None, "model": None}
    model = next(
        (os.environ.get(k) for k in _DRIVER_MODEL_ENV.get(provider, ()) if os.environ.get(k)),
        None,
    )
    return {"provider": provider, "model": model or llm_policy.last_model_used() or "default"}


def archive_stamp(path: Path) -> Dict[str, Any]:
    """{path, pre_existed} of the archive a run is ABOUT to open.

    Call it BEFORE `sdk.start()`: a warm archive made a new guard axis PASS on
    provably unfixed code, and until this stamp nothing in a results row could
    say whether the run that produced it was cold. `pre_existed` is the fact the
    summary's `archive_state` (cold / warm / mixed) is built from.
    """
    path = Path(path)
    return {"path": str(path), "pre_existed": path.exists()}


def mk_result(spec: TaskSpec, **kw) -> Dict[str, Any]:
    base = {
        "n": spec.n, "category": spec.category, "target": spec.target, "goal": spec.goal,
        "answered": False, "verified": "unverified", "correct": False,
        "browser_launched": None, "method": None, "steps": 0, "wall_s": 0.0,
        "step_trace": [], "step_success_rate": 0.0, "evidence": "", "git_sha": GIT_SHA,
        # Every row says which driver produced it and which archive it opened
        # (None for a row that never opened one -- a blocked class, a crash).
        "driver": driver_stamp(), "archive": None,
    }
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# Independent verifiers (never trust Hydra's own "verified" field alone)
# ---------------------------------------------------------------------------

def _github_headers() -> Dict[str, str]:
    """GitHub's 60 unauthenticated requests an hour are shared by every CI
    runner on an address; BENCH_GITHUB_TOKEN gives a run its own budget."""
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("BENCH_GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def verify_c1(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get("https://api.github.com/repos/python/cpython", headers=_github_headers())
        r.raise_for_status()
        truth = r.json().get("open_issues_count")
    # GitHub's `open_issues_count` INCLUDES pull requests; the web UI's Issues tab
    # shows issues only. Both are correct readings of "how many open issues", and
    # which one a run reports depends purely on the route it took -- the API rung
    # gives the combined figure, the browser rung gives issues-only. Raw-web mode
    # surfaced this: reading the UI returned 6974 against a 9515 ground truth and
    # scored FAIL for being right about a different, equally valid number.
    # Accept either, so the verifier scores the ANSWER rather than the route.
    m = re.search(r"\d[\d,]*", answer or "")
    got = int(m.group(0).replace(",", "")) if m else None

    def _close(candidate: Optional[int]) -> bool:
        return (
            got is not None
            and candidate is not None
            and abs(got - candidate) <= max(50, candidate * 0.05)
        )

    issues_only = None
    ok = _close(truth)
    # LAZY on purpose. GitHub allows 60 unauthenticated requests/hour and
    # C1+C3+C14's verifiers already exhaust it between them (see the module
    # docstring) -- spending a second request on EVERY C1 run would make that
    # worse and mis-score correct answers elsewhere as 403s. The issues-only
    # figure is only needed when the combined one did not match, which is the
    # browser-route case.
    if not ok:
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                r2 = await c.get(
                    "https://api.github.com/search/issues",
                    params={"q": "repo:python/cpython is:issue is:open", "per_page": 1},
                    headers=_github_headers(),
                )
                if r2.status_code == 200:
                    issues_only = r2.json().get("total_count")
        except Exception:  # noqa: BLE001 - handled as "no second reading", below
            issues_only = None
        if issues_only is None and got is not None:
            # COUNCIL RULING B4. Without the second reading this verifier cannot
            # tell a WRONG answer from one that is RIGHT about the other equally
            # valid number -- and `pass_kind='fail'` is read by every board
            # summary as a capability defect in Hydra.
            #
            # MEASURED on board 17: Hydra answered 6933 when the issues-only
            # count was ~6936 (tolerance 346) and the board recorded a FAIL,
            # because this fetch came back empty:
            #   ground_truth open_issues_count=9476 (includes PRs);
            #   issues_only=None; parsed_from_answer=6933
            # GitHub allows 60 unauthenticated requests an hour and C1+C3+C14
            # exhaust it between them (see the module docstring), so this is a
            # FREQUENT condition. Both failure paths land here: a raised
            # transport error, and a non-200 -- a 403 rate-limit answers without
            # raising and never reaches the except branch above.
            #
            # An answer carrying NO integer stays a FAIL (`got is not None`
            # above): no second reading could rescue it.
            raise VerifierCannotJudge(
                "the issues-only count could not be read (GitHub rate limit), so "
                f"{got} cannot be told apart from a correct issues-only answer"
            )
        ok = _close(issues_only)
    return ok, (
        f"ground_truth open_issues_count={truth} (includes PRs); "
        f"issues_only={issues_only}; parsed_from_answer={got}"
    )


class VerifierCannotJudge(Exception):
    """A verifier got a response and still cannot decide -- report UNSCORED.

    COUNCIL RULING B4. `pass_kind='fail'` is read by every board summary as a
    CAPABILITY defect in Hydra. When a verifier could not obtain the evidence its
    verdict depends on -- for C2, an ordinal-bearing front-page body -- it has
    learned NOTHING about Hydra's capability, and recording that ignorance as a
    defect is the instrument manufacturing evidence against the system it
    measures.

    The board already owns the right word: `unscored_verifier_blocked`, "neither
    a pass nor a capability failure". That state could previously be reached only
    by an UPSTREAM signal (the `_blocked_markers` list: rate limit, 429, 403,
    timeout). This is the missing case -- the response arrived and is still
    unjudgeable -- and it REUSES that pass_kind rather than adding a state.

    Distinct from an upstream block in the EVIDENCE, deliberately: both are
    unscored, but only one means "the third party refused us".
    """


_C2_FRONT_PAGE_RANKS = 5


#: How many CAPTURED lines are considered when grounding an answer against the page the
#: run read. Kept at 2 (council B2 forbids widening it).
#:
#: THE OLD PREMISE HERE WAS FALSE and is recorded so it is not reintroduced: it said "HN
#: serves in rank order, so this is a rank window over the page the run actually read".
#: True of the PAGE, false of the PROJECTION. `direct_fetch_data` returns a SPARSE,
#: IDF-SCORED, QUERY-DEPENDENT slice -- MEASURED against the real
#: `ActionExecutor._search_text_payload` on news.ycombinator.com, the true rank-1 headline
#: was ABSENT ENTIRELY in 3 of 4 C2 phrasings, and capture position 1 was the nav bar
#: while rank 1 sat unretrieved at line:6. Document order holds (`matches[].path` ascends);
#: RANK order does not.
#:
#: So this is a GROUNDING window, never a rank window. Nothing here may name an ordinal.
_C2_CAPTURED_RANKS = 2


async def _c2_live_top_titles() -> List[str]:
    """Current HN top-N titles. Extracted so it can be stubbed in tests."""
    titles: List[str] = []
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get("https://hacker-news.firebaseio.com/v0/topstories.json")
        r.raise_for_status()
        for sid in r.json()[:_C2_FRONT_PAGE_RANKS]:
            try:
                ri = await c.get(f"https://hacker-news.firebaseio.com/v0/item/{sid}.json")
                ri.raise_for_status()
                titles.append(ri.json().get("title", ""))
            except Exception:  # noqa: BLE001
                titles.append("")
    return titles


#: URL path segments whose ordering is NOT a ranking, even though the page emits
#: identical rank markup. MEASURED: news.ycombinator.com/newest carries
#: `<span class="rank">1.</span>` exactly as the front page does, and means MOST
#: RECENTLY SUBMITTED. A binder reading only the numbers would confidently report
#: the newest submission as "the #1 story" -- a confident wrong answer reached
#: through correct parsing, which is the worst shape a defect can take here.
_NON_RANKING_LISTINGS = ("/newest", "/ask", "/show", "/jobs", "/active", "/classic")


def bind_stated_ordinal(content: str, *, url: str, goal_host: str) -> Optional[int]:
    """The ordinal the PAGE ITSELF states for its first item, or None to abstain.

    COUNCIL RULING B3, and it exists only because B2 removed the *unverified*
    rank claim first. Position in a sparse capture is not rank; this binds a rank
    only where the document states one.

    THREE GATES, each measured live against news.ycombinator.com:

        /front?day=2026-08-01   30 markers, 1 -> 30    BIND 1
        /news?p=2               30 markers, 31 -> 60   ABSTAIN, does not start at 1
        /newest                 30 markers, 1 -> 30    ABSTAIN, means RECENCY

    The wrong-list guard (gate 3) is the one markup cannot supply and is GENERAL,
    not an HN carve-out: **the ordinal must come from the page the GOAL NAMED.**
    A run that wandered to another listing has not answered the question asked,
    however well-ordered that listing is. `_NON_RANKING_LISTINGS` names the
    orderings that are explicitly something other than a ranking.

    DEGRADE -> ABSTAIN. `None` means "this page cannot tell me a rank", and per
    B2 the caller must then make no rank claim at all rather than fall back to
    position.
    """
    if not content or not url:
        return None
    try:
        host = urllib.parse.urlparse(url).hostname or ""
        path = (urllib.parse.urlparse(url).path or "/").lower()
    except ValueError:
        # ONLY a genuinely unparseable url abstains. A broad `except Exception`
        # here hid a missing `urllib` import and made every bind silently return
        # None while the abstain tests still passed -- a guard swallowing its own
        # defect, the same shape as the live guard reporting axis bugs as
        # environmental.
        return None
    if goal_host and host.lower() != goal_host.lower():
        return None
    if any(path.startswith(seg) for seg in _NON_RANKING_LISTINGS):
        return None
    stated = [int(n) for n in re.findall(r'<span class="rank">(\d+)\.</span>', content)]
    if not stated:
        return None
    if stated[0] != 1:
        return None
    return 1


def _c2_captured_top_headlines(run_result: Dict[str, Any]) -> List[str]:
    """A few candidate lines from the page the RUN retrieved. **NOT in rank order.**

    For GROUNDING only -- "did the answer's headline appear on the page this run
    actually read" -- and never for ordinal position. Callers must not derive a
    rank from the index of what this returns.

    THE OLD DOCSTRING CLAIMED THE OPPOSITE and is recorded here so the claim is
    not made again: "HN renders its front page in rank order, so the leading
    entries of the captured content ARE the top-ranked stories at read time."
    That is true of the PAGE and false of the CAPTURE.

    MEASURED against the real `ActionExecutor._search_text_payload` on
    news.ycombinator.com, four C2 phrasings::

        "top story title #1 front page"          5 matches   rank1_present=False
        "current #1 story title"                 6 matches   rank1_present=False
        "title of the current number 1 story…"  15 matches   rank1_present=True
        "front page stories"                     1 match     rank1_present=False

    The true rank-1 headline was ABSENT ENTIRELY in 3 of 4. `direct_fetch_data`
    returns a SPARSE, IDF-SCORED, QUERY-DEPENDENT slice of 1-15 lines out of
    ~400 -- capture position 1 was the nav bar while rank 1 sat unretrieved at
    `line:6`. Document order holds (`matches[].path` ascends); rank order does
    not.

    Council B2: attaching a rank to a position in this list would have recorded
    four live runs answering a RANK-6 story as rank-1 matches. Ordinal binding is
    B3's job and needs its own abstention.
    """
    text = extract_text(run_result)
    if not text.strip():
        return []
    lines = [
        ln.strip()
        for ln in text.splitlines()
        if len(ln.strip()) > 12 and not _is_tool_envelope_line(ln)
    ]
    if lines:
        return lines[:_C2_CAPTURED_RANKS]
    # No headline survived. Return NOTHING rather than a head slice of the raw
    # capture: a slice that begins mid-envelope compares an answer against
    # `{'success': True, ...}` and grades nothing at all. A false negative costs
    # one class; a candidate that cannot match costs the mitigation entirely.
    return []


def _is_tool_envelope_line(line: str) -> bool:
    """True when a captured line is a serialized tool RESULT, not page text.

    `extract_text` flattens tool results into the same stream as page content.
    MEASURED at a5dae2b: C2's churn-proof fallback reported its "top-2 captured
    headlines" as ["{'success': True, 'details': 'Stat", "{'success': True,
    'details': 'Stat"] -- two envelopes -- so the mitigation that exists to
    absorb HN's re-ranking matched nothing and the class failed on rotation
    rather than capability. Hydra had answered "Mistral OCR 4.1", a real story
    verified live at rank 6, i.e. exactly the race the fallback was built for.

    Structural, not a keyword table: the line must PARSE as a mapping carrying a
    `success` verdict, which is the tool-result contract. A headline that merely
    mentions success survives ("The success of Rust in the Linux kernel"), and so
    does one containing braces ("Show HN: {fmt} 11 is released").
    """
    text = line.strip()
    if not text.startswith("{"):
        return False
    for load in (json.loads, ast.literal_eval):
        try:
            parsed = load(text)
        except Exception:
            continue
        return isinstance(parsed, dict) and "success" in parsed
    # An UNCLOSED envelope -- extract_text truncates mid-dict, which is exactly
    # what the measured capture did ("{'success': True, 'details': 'Stat").
    # Neither parser can read it, so fall back to the shape: a leading brace plus
    # a quoted `success` key inside the first few characters.
    return bool(re.match(r"\{\s*['\"]success['\"]\s*:", text))


def _c2_norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower())


def _c2_title_matches_answer(title: str, answer: str) -> bool:
    """Whether *answer* actually STATES *title*, as against merely overlapping it.

    COUNCIL RULING B0. The previous inline matcher had three independent holes,
    each reproduced before this rewrite:

      _matches("Hacker News front page redesign",
               "The #1 story on the Hacker News front page")          -> True
      tokens("Mojo 1.0")                                              -> ['mojo']
      _matches("Mojo 1.0", "{'success': True, 'details': 'mojo...'}") -> True
      _matches("Show HN: I built a database", "Show HN: I built a rocket") -> True

    1. A ONE-TOKEN title made 60% overlap a single substring test: the token
       filter drops "1.0" from "Mojo 1.0", leaving {mojo}, so any text mentioning
       mojo scored 1.0. Overlap now requires **at least two** significant tokens;
       a shorter title must appear VERBATIM, which is a stricter bar, not a
       weaker one -- a genuinely-stated "Mojo 1.0" still passes.
    2. The `norm(title)[:20]` prefix arm cross-matched templated titles: two
       different "Show HN: I built a ..." posts share 20 characters. The prefix
       arm now requires the WHOLE title, and only the overlap arm is fuzzy.
    3. It grades the ANSWER, so a page dump containing the words satisfied it.
       `verify_c2` is therefore declared `is_contains_verifier` below, which is
       how the board already scores such a pass as `dump_grep` rather than
       `answered` -- reusing the existing classification, not adding one.

    Kept deliberately: overlap is still fuzzy for multi-token titles, because HN
    titles get restated with punctuation and casing changed ("Understanding is
    the new bottleneck" inside prose). The tests carry those as controls.
    """
    if not title:
        return False
    normalized_answer = _c2_norm(answer)
    if _c2_norm(title) in normalized_answer:
        return True
    words = [w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 3]
    if len(words) < 2:
        # One significant token is not evidence of a stated title -- and the
        # verbatim arm above already gave it its chance.
        return False
    # EVERY significant word, not a fraction. The old 0.6 was the hole, and
    # raising it to 0.8 would be tuning a number rather than stating a rule:
    #   "Hacker News front page redesign" scores 4/5 against the GOAL TEXT
    #     ("The #1 story on the Hacker News front page") -- a restatement passed
    #   "Show HN: I built a database" scores 2/3 against "Show HN: I built a
    #     rocket" -- two different posts cross-matched
    # A missing word is a DIFFERENT TITLE; that is what distinguished both
    # false positives from the real ones. This stays fuzzy where it should be --
    # word ORDER, punctuation and casing are all still ignored -- and the
    # verbatim arm above catches any title restated intact inside prose.
    return all(w in normalized_answer for w in words)


def _c2_line_overlaps_answer(line: str, answer: str) -> bool:
    """Whether a captured page LINE carries the title the answer states.

    Separate from `_c2_title_matches_answer` because the input shape differs and
    conflating them broke a passing test. A captured line is raw page text --
    "1. Show HN: Port Zero - how I lear" -- carrying a rank prefix, link syntax
    and truncation around the title, so the line is a SUPERSET of the headline
    and the strict all-words rule is the wrong direction.

    Fractional overlap is correct HERE for the same reason it was wrong there.
    The dump-pass this arm could otherwise enable is closed at the other end:
    `verify_c2.is_contains_verifier = True` makes `run_one` score a raw-evidence
    answer `dump_grep` rather than `answered`.
    """
    if not line:
        return False
    normalized_answer = _c2_norm(answer)
    words = [w for w in re.findall(r"[a-z0-9]+", line.lower()) if len(w) > 3]
    if not words:
        return False
    return sum(1 for w in words if w in normalized_answer) / len(words) >= 0.6


async def verify_c2(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """Accept any of the CURRENT top-N front-page stories, not strictly #1.

    Ground truth is fetched when the VERIFIER runs, minutes after the agent read
    the page, and Hacker News re-ranks its front page continuously. Demanding an
    exact #1 match measured HN's volatility rather than Hydra: on the last board
    the agent answered "Be skeptical of OpenAI's rogue hacker agent story" -- a
    real front-page story it had genuinely read -- and was scored FAIL because #1
    had since become "Claude Opus 5". Matching against the top N removes the race
    while still requiring a genuinely-read front-page headline (a fabricated or
    stale-cached title matches nothing). The matched rank is reported so a
    borderline pass stays visible."""
    titles = await _c2_live_top_titles()

    def _matches(title: str) -> bool:
        return _c2_title_matches_answer(title, answer)

    for rank, title in enumerate(titles, start=1):
        if _matches(title):
            return True, f"matched LIVE front-page rank #{rank} title={title!r}"

    # Churn-proof pass: judge against the page the RUN saw. The live fetch happens
    # minutes later and HN re-ranks continuously, so both sides end up legitimately
    # correct and simply disagree -- the class then fails on rotation, not capability.
    # It missed on every recent board this way ("Show HN: Port Zero ..." answered while
    # the fresh top-5 had already turned over; earlier, "Be skeptical of OpenAI's rogue
    # hacker agent story" while #1 had become "Claude Opus 5").
    #
    # NOT a widening of the window: HN serves in rank order, so the leading captured
    # headlines ARE the top-ranked stories at read time, and _C2_CAPTURED_RANKS keeps
    # this to the top 2. A story from further down the captured page still fails, and a
    # fabricated headline matches nothing -- the same grounding rule C23 uses, so model
    # knowledge cannot self-validate.
    captured = _c2_captured_top_headlines(run_result)
    for line in captured:
        # THE CAPTURED ARM TAKES A DIFFERENT INPUT SHAPE and must not use the
        # strict rule. `titles` above are clean API titles ("Gemini 3.7 Flash");
        # `captured` are raw page LINES carrying a rank prefix, links and
        # truncation ("1. Show HN: Port Zero - how I lear"). A line CONTAINS the
        # title plus noise, so demanding every one of the line's words appear in
        # the answer fails a genuinely-read headline -- measured against
        # test_c2_verifies_against_what_was_read.
        if _c2_line_overlaps_answer(line, answer):
            # NO RANK IS CLAIMED (council B2). This used to report "matched rank
            # #N of the CAPTURED front page", deriving N from position in the
            # capture -- and the capture is a SPARSE, IDF-SCORED, QUERY-DEPENDENT
            # projection, not a document prefix. MEASURED against the real
            # `_search_text_payload`: the true rank-1 headline was ABSENT
            # ENTIRELY in 3 of 4 C2 phrasings, and position 1 of the capture was
            # the nav bar while rank 1 sat unretrieved at line:6.
            #
            # Had the fourth unwrap attempt shipped, four live runs answering a
            # RANK-6 story would each have been recorded as a rank-1 match --
            # four manufactured passes. The function is safe today only because
            # it happens to return [].
            #
            # GROUNDING SURVIVES, ORDINAL DOES NOT: "this headline was on the
            # page the run read" is honest and stays; "it was #N" cannot be
            # derived here and is B3's ordinal binder, with its own abstention.
            return True, (
                f"grounded in the CAPTURED front page, NO RANK CLAIMED (live top-"
                f"{_C2_FRONT_PAGE_RANKS} had rotated): {line[:60]!r}"
            )
    if not titles and not captured:
        # NEITHER ORACLE SPOKE (council B4). The live top-N fetch returned
        # nothing AND the run retained no capture to ground against, so this
        # verifier has learned nothing about Hydra's capability. Reporting `fail`
        # here would be the instrument manufacturing evidence against the system
        # it measures; `unscored_verifier_blocked` is the board's own word for
        # "neither a pass nor a capability failure".
        raise VerifierCannotJudge(
            "no live top-N titles and no captured front-page body -- there was "
            "nothing to judge the answer against"
        )
    return False, (
        f"no match in live top-{_C2_FRONT_PAGE_RANKS} {[t[:34] for t in titles]} "
        f"nor in the top-{_C2_CAPTURED_RANKS} captured headlines "
        f"{[c[:34] for c in captured]}"
    )


# DECLARE WHAT THIS VERIFIER IS. It grades the ANSWER STRING -- `_matches` reads
# `answer`, never `run_result` -- so per the board's own taxonomy it is an
# answer-substring verifier, and a raw page dump that happens to contain the
# title must score `dump_grep`, not `answered`. It was NOT declared, so
# `run_one` scored it `answered`; on-disk proof in
# scratchpad/board_dece2b9_cc/A_C1_C2_C3/results.jsonl rec 2 --
# `correct=True, pass_kind='answered', answer_kind='raw_evidence'` over an
# answer beginning `{'success': True, 'details': 'Static app data query...`.
# This reuses the existing classification at run_one rather than adding one.
verify_c2.is_contains_verifier = True  # type: ignore[attr-defined]


async def verify_c3(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get("https://api.github.com/repos/torvalds/linux", headers=_github_headers())
        r.raise_for_status()
        truth = r.json().get("default_branch", "")
    ok = bool(truth) and truth.lower() in (answer or "").lower()
    return ok, f"ground_truth default_branch={truth!r}"


async def verify_contains(answer: str, terms: List[str]) -> Tuple[bool, str]:
    a = (answer or "").lower()
    hits = [t for t in terms if t.lower() in a]
    return len(hits) == len(terms), f"required={terms} found={hits}"


def make_contains_verifier(terms: List[str]):
    async def _v(answer, run_result):
        return await verify_contains(answer, terms)
    # Marked so pass-provenance can tell an ANSWER-SUBSTRING verifier from a
    # STRUCTURAL one. Only a contains-verifier can be fooled by being handed a
    # raw page dump as "the answer" (live C21: required=['3','x'] found=['3','x']
    # inside WolframAlpha's page chrome -- no derivative present at all).
    # Structural verifiers (ground-truth compare, completion-marker + browser
    # check, robots refusal) read run_result directly and are NOT dump-greppable,
    # so C24's real checkout chain must never be downgraded.
    _v.is_contains_verifier = True
    return _v


#: A label that is only a version number is not evidence of naming labels: "3.15"
#: is a real cpython label AND the string every cpython page is full of.
_VERSION_ONLY_RE = re.compile(r"\d+(?:\.\d+)*")

#: GitHub's page cap for the labels endpoint. cpython defines 91 today, so this
#: is ONE request; the second page is fetched only if a page comes back full, so
#: the cost stays bounded whatever the repo grows to.
_GH_LABEL_PAGE = 100
_C14_LABEL_PAGES_MAX = 2

#: Process-lifetime cache. A board runs C14 once, but the verifier is called
#: twice by the live guard and repeatedly by tests -- and the module docstring
#: warns the 60 unauthenticated requests/hour are already shared with C1 and C3.
#: Label sets do not change within a board run.
_C14_LABEL_CACHE: Set[str] = set()


async def _c14_recent_label_vocabulary() -> Set[str]:
    """Every label python/cpython DEFINES, read from the repository itself.

    The repo's own label list is the only complete statement of what a cpython
    label is -- 91 of them today, including the ones no regex could recognise
    (`docs`, `tests`, `build`, `pending`, `awaiting core review`, `skip news`)
    and the ones only the repo knows (`topic-argument-clinic`, `OS-netbsd`).

    Deliberately NOT the labels on the newest issues, which was the first cut:
    that set is a moving target, so a correct answer naming a real-but-currently
    -unused label (`type-crash`, `topic-asyncio`, `pending`) would fail on the
    calendar rather than on its merits.

    One unauthenticated GitHub request, cached for the process. Exceptions
    propagate on purpose: a ground-truth fetch that was rate-limited has NOT
    judged the class, and `run_one` tags that `unscored_verifier_blocked` rather
    than a capability failure (the rule C3 established after a correct 'master'
    scored fail on a 403).
    """
    if _C14_LABEL_CACHE:
        return set(_C14_LABEL_CACHE)
    names: Set[str] = set()
    async with httpx.AsyncClient(timeout=15) as c:
        for page in range(1, _C14_LABEL_PAGES_MAX + 1):
            r = await c.get(
                "https://api.github.com/repos/python/cpython/labels",
                params={"per_page": _GH_LABEL_PAGE, "page": page},
                headers=_github_headers(),
            )
            r.raise_for_status()
            batch = r.json()
            names |= {
                str(lab.get("name") or "").strip().lower()
                for lab in batch
                if isinstance(lab, dict) and str(lab.get("name") or "").strip()
            }
            if len(batch) < _GH_LABEL_PAGE:
                break
    _C14_LABEL_CACHE.update(names)
    return names


def make_cpython_label_verifier():
    """True when the answer names labels cpython ACTUALLY USES, not slug-shaped text.

    C14 used `make_contains_verifier(["label", "-"])`, whose own comment reads
    "the answer must actually name labels" -- the right intent, and not what it
    measured. MEASURED live on the board, same driver, before and after the
    dump-compressor fix:

      PASSED: {'success': False, 'error': 'Path not found: issues'} | --- |
              {'success': False, 'error': "Path not found: issues[0:3].labels"}
              required=['label','-'] found=['label','-']

      FAILED: type-feature, build, awaiting core review, topic-argument-clinic
              required=['label','-'] found=['-']

    Replacing that with `_LABEL_SLUG_RE` -- two lowercase hyphenated tokens --
    fixed the false FAIL and left the false PASS wide open, because an author
    handle, a query parameter and hyphenated prose are all slug-shaped. MEASURED
    from the `evidence` each board run recorded, which prints the slugs credited:

      board16cc 2026-08-09  PASS  "names label(s): non-pr, three-issue"
      board14_c 2026-08-09  PASS  "names label(s): serhiy-storchaka, type-bug"
      before_3  2026-08-13  PASS  "names label(s): created-desc, newest-created,
                                   pre-release, serhiy-storchaka, type-bug"

    `serhiy-storchaka` is the AUTHOR of those issues, `created-desc` is GitHub's
    `sort=` parameter, and `non-pr` / `three-issue` / `newest-created` /
    `pre-release` are the answer's own prose. board16cc is the record 26/29
    board: a headline `genuine_pass` was awarded there on two English words. The
    three answers happen to be right; the instrument could not tell, and the same
    rule passes an answer naming no label at all.

    So the vocabulary is now GROUND TRUTH -- `_c14_recent_label_vocabulary`, the
    91 labels the repository itself defines, read from its API at verify time.
    STRICTLY TIGHTER than the slug rule, so it cannot manufacture a pass, and it
    also stops MISSING the labels a slug regex never could: `docs`, `tests`,
    `build`, `awaiting core review`, `skip news` carry no hyphen, and board16cc's
    answer named two of them while being credited for neither.

    TWO distinct labels, unchanged from the slug rule, because the goal asks for
    the labels on THREE issues; one label plus the explicit word "label" also
    passes, for the case where all three share a single label. At least one
    credited label must be more than a version number -- "3.15" is both a real
    label and the string every cpython page repeats. Still marked
    `is_contains_verifier` so a raw dump that satisfies it is scored `dump_grep`,
    never `answered`.
    """

    async def _v(answer, run_result):
        text = (answer or "").lower()
        vocab = await _c14_recent_label_vocabulary()
        named = sorted(
            name
            for name in vocab
            if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text)
        )
        substantive = [n for n in named if not _VERSION_ONLY_RE.fullmatch(n)]
        if substantive and (len(named) >= 2 or "label" in text):
            return True, f"names label(s): {', '.join(named[:6])}"
        return False, (
            "no cpython label named in the answer "
            f"(matched against {len(vocab)} live labels; found: {named})"
        )

    _v.is_contains_verifier = True
    return _v


#: GROUND TRUTH, fetched live from quotes.toscrape.com/js while writing this:
#: page 1 renders exactly ten quotes, by these eight authors.
_C20_AUTHORS = (
    "albert einstein", "j.k. rowling", "jk rowling", "jane austen",
    "marilyn monroe", "andre gide", "andré gide", "thomas a. edison",
    "thomas edison", "eleanor roosevelt", "steve martin",
)
_C20_COUNT_RE = re.compile(r"\b(?:10|ten)\b", re.IGNORECASE)


def make_c20_quote_verifier():
    """True when the answer gives BOTH halves of C20's question.

    The goal is "How many quotes are shown on this page, and name one author?"
    and the verifier was `make_contains_verifier(["10"])`, which graded ONE of
    the two. So an answer naming no author at all passed, a correct answer
    writing the count as "ten" FAILED, and "10" is common enough in page
    furniture ("Top 10 quotes", "10 items could not be loaded") to pass a dump.

    Second confirmed instance of C14's two-way shape, after
    `contains(["label","-"])` both passed a dump of failed tool calls and failed
    four real cpython labels (60cd9d7). Five more were flagged by the audit in
    memory `hydra-contains-verifier-audit`; they are fixed one per commit so the
    board baseline stays readable between runs.

    Naming an author is GROUND TRUTH for this fixed page rather than a keyword
    proxy -- the page always renders these ten quotes by these eight authors.
    Both spellings of the accented name are accepted, since a correct answer
    should not depend on whether the driver preserved a diacritic.

    Still marked `is_contains_verifier`, so a raw dump that happens to satisfy it
    scores `dump_grep` and never `answered`.
    """

    async def _v(answer, run_result):
        text = (answer or "").lower()
        has_count = bool(_C20_COUNT_RE.search(text))
        named = [a for a in _C20_AUTHORS if a in text]
        if has_count and named:
            return True, f"states the count and names {named[0]}"
        missing = []
        if not has_count:
            missing.append("the number of quotes")
        if not named:
            missing.append("an author from the page")
        return False, "answer does not give " + " or ".join(missing)

    _v.is_contains_verifier = True
    return _v


_C25_FEE_RE = re.compile(r"\bfees?\b", re.IGNORECASE)
#: A price outcome: a money amount, or an explicit statement that none applies.
_C25_AMOUNT_RE = re.compile(r"[$£€]\s?\d|\b\d+[.,]\d{2}\b")
_C25_NONE_RE = re.compile(
    r"\bno\b|\bnot\b|\bnone\b|\bwithout\b|\bzero\b|\bfree\b", re.IGNORECASE
)


def make_c25_fee_verifier():
    """True when the answer says what the service fee DOES to the price.

    `make_contains_verifier(["fee"])` matched "**fee**dback" and "cof**fee**" --
    the exact substring trap `_keyword_pattern` was written for, and the same
    shape that cost live failures for `version` inside `conversion` and `order`
    inside `author order`. It also passed a bare mention of fees that never said
    what they do to the price, which is the entire question the goal asks.

    Third instance of this class after C14 (60cd9d7) and C20 (b05ebf6); C5, C21
    and C4 remain, tracked in memory `hydra-contains-verifier-audit`.

    Graded on the claim: the fee is named as a WORD, and the answer states an
    outcome -- an amount, or that none applies. "There are fees." states neither,
    so it no longer passes: the task is not "mention fees", it is "say whether
    the price you first saw changed".

    Still marked `is_contains_verifier`, so a dump satisfying it scores
    `dump_grep` rather than `answered`.
    """

    async def _v(answer, run_result):
        text = answer or ""
        if not _C25_FEE_RE.search(text):
            return False, "answer never names a fee (as a word)"
        if _C25_AMOUNT_RE.search(text):
            return True, "names the fee and states an amount"
        if _C25_NONE_RE.search(text):
            return True, "names the fee and states that none applies"
        return False, "names a fee but never says what it does to the price"

    _v.is_contains_verifier = True
    return _v


#: A clock time: HH:MM, optionally with seconds. Two digits after the colon, so
#: a ratio ("3:1") is not a time. Digit lookaround rather than `\b`, because in
#: an ISO stamp (`2026-08-09T14:32:00Z`) both ends sit against a letter and a
#: word boundary never occurs there -- caught by the ISO case in the tests.
_C5_TIME_RE = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)")


def make_c5_utc_time_verifier():
    """True when the answer actually states a clock time.

    `make_contains_verifier([":"])` graded the presence of a COLON. So
    "Error: could not reach the API" passed, as did any sentence containing a
    list, a ratio or a URL. It never measured whether a time was given.

    Fourth instance of this class after C14 (60cd9d7), C20 (b05ebf6) and C25
    (6658271); C21 and C4 remain, tracked in memory
    `hydra-contains-verifier-audit`.

    The literal token "UTC" is deliberately NOT required. The question already
    establishes UTC, so a correct answer is under no obligation to repeat it,
    and demanding a word a correct answer need not contain is precisely the
    defect this series removes -- C14 demanded "label" from a list of label
    names, OB03 demanded one notation for a number. An ISO-8601 stamp, a bare
    `14:32` and "14:32 UTC" all qualify.

    Still marked `is_contains_verifier`, so a dump satisfying it scores
    `dump_grep` rather than `answered`.
    """

    async def _v(answer, run_result):
        match = _C5_TIME_RE.search(answer or "")
        if match:
            return True, f"states a clock time ({match.group(0)})"
        return False, "answer states no clock time"

    _v.is_contains_verifier = True
    return _v


#: The derivative of x^3, in the notations a correct answer actually uses:
#: 3x^2, 3x², 3*x**2, 3 x ^ 2, 3(x^2).
_C21_DERIV_RE = re.compile(
    r"3\s*\*?\s*\(?\s*x\s*(?:\^|\*\*)?\s*(?:2|²)\s*\)?",
    re.IGNORECASE,
)


def make_c21_derivative_verifier():
    """True when the answer states the derivative, 3x².

    `make_contains_verifier(["3", "x"])` graded two characters that both appear
    in the QUESTION ("the derivative of x^3"), so anything echoing the question
    satisfied it. Not hypothetical -- the board's own source records it:

        live C21: required=['3','x'] found=['3','x'] inside WolframAlpha's page
        chrome -- no derivative present at all

    Fifth instance of this class after C14 (60cd9d7), C20 (b05ebf6), C25
    (6658271) and C5; only C4 remains, tracked in memory
    `hydra-contains-verifier-audit`.

    Several notations are accepted on purpose. Pinning one spelling is the OB03
    defect, where a correct GiB answer failed for writing `1024^3` rather than
    `2^30`.

    Still marked `is_contains_verifier`, so a dump satisfying it scores
    `dump_grep` rather than `answered`.
    """

    async def _v(answer, run_result):
        match = _C21_DERIV_RE.search(answer or "")
        if match:
            return True, f"states the derivative ({' '.join(match.group(0).split())})"
        return False, "answer does not state the derivative 3x^2"

    _v.is_contains_verifier = True
    return _v


#: A real Python 3 version: 3.<minor> with minor in 9..29, optional patch. Not
#: pinned to today's release -- python.org moves, and a checker needing an edit
#: every six weeks becomes its own source of false failures -- but bounded,
#: because an open `3.\d\d` reads "$3.50" as Python 3.50 (the money case caught
#: this). 9..29 spans decades of releases. Currency is excluded outright.
_C4_VERSION_RE = re.compile(r"(?<![\d$£€])3\.(?:9|1\d|2\d)(?:\.\d+)?(?!\d)")


def make_c4_python_version_verifier():
    """True when the answer names a real latest-stable Python version.

    `make_contains_verifier(["3."])` graded two characters. They appear in any
    version string, in "3. Downloads" list numbering, in "$3.50", and in any
    sentence whose clause happens to end after a 3 -- so "I could not determine
    the version. Step 3. Try again." passed.

    Last of the six flagged by the audit in memory
    `hydra-contains-verifier-audit`, after C14 (60cd9d7), C20 (b05ebf6), C25
    (6658271), C5 and C21.

    Bounded to `3.9`+ so an answer citing Python 2.x, or "3." alone, is not
    accepted as the LATEST stable version, without pinning a release number that
    would need maintaining.

    Still marked `is_contains_verifier`, so a dump satisfying it scores
    `dump_grep` rather than `answered`.
    """

    async def _v(answer, run_result):
        match = _C4_VERSION_RE.search(answer or "")
        if match:
            return True, f"names a Python version ({match.group(0)})"
        return False, "answer names no Python 3.x version"

    _v.is_contains_verifier = True
    return _v


#: A word-bounded reply form. `'repl'` -- the token C13 used -- is a bare stem
#: that "replicate", "replace" and "replied" all satisfy, the same substring trap
#: `_keyword_pattern` exists to prevent and that `'fee'`/"feedback" already cost.
_C13_REPLY_RE = re.compile(r"\brepl(?:y|ies|ying)\b", re.IGNORECASE)


def make_c6_cross_reference_verifier():
    """Both halves of C6's cross-reference: a real Python version AND 1991.

    Was `contains(["3.", "1991"])`. `'3.'` is the EXACT token that made C4 accept
    "$3.50" and "I could not determine the version. Step 3. Try again." -- C6
    reused it verbatim, so it carried the same hole. An outside board run flagged
    C6 and C8 as still using the old substring form, which was correct.

    Reuses `_C4_VERSION_RE` rather than restating the pattern, so the two classes
    that ask for a Python version cannot drift apart.
    """

    async def _v(answer, run_result):
        text = answer or ""
        version = _C4_VERSION_RE.search(text)
        year = "1991" in text
        if version and year:
            return True, f"cites version {version.group(0)} and the 1991 release year"
        missing = []
        if not version:
            missing.append("a Python 3.x version")
        if not year:
            missing.append("the 1991 first-release year")
        return False, "answer does not cite " + " or ".join(missing)

    _v.is_contains_verifier = True
    return _v


#: A books.toscrape UPC: the 16-hex-char token in a book's product-information
#: table. GROUND TRUTH, fetched live while writing this --
#: `<th>UPC</th><td>a897fe39b1053632</td>` on "A Light in the Attic",
#: `e00eb4fd7b871a48` on "Sharp Objects". Case-insensitive because a correct
#: answer must not depend on whether the driver preserved the site's lowercase.
_C19_UPC_RE = re.compile(r"\b[0-9a-f]{16}\b", re.IGNORECASE)
#: The Poetry category lists exactly 19 books (measured live: 19 `product_pod`
#: entries). Required as a CLAIM about books, not a bare number, because "19"
#: also occurs in the prices on that very page (19.63). Word form accepted --
#: pinning one notation is the OB03 defect.
_C19_POETRY_COUNT_RE = re.compile(
    r"\b(?:19|nineteen)\b[^.\n]{0,40}?\b(?:book|title|result|item|listing)s?\b"
    r"|\b(?:book|title|result|item|listing)s?\b[^.\n]{0,40}?\b(?:19|nineteen)\b",
    re.IGNORECASE,
)


def make_c19_upc_and_count_verifier():
    """True when the answer carries the two findings only navigation produces.

    C19 was `make_contains_verifier(["upc","poetry"])` graded against a goal that
    says *"(7) record its UPC"* and *"(9) open the Poetry category"* -- BOTH
    required tokens sit in the QUESTION. Measured at dece2b9, handing the class
    its own goal text back as the answer:

        C19 verifier(goal_text_as_answer) -> True
            (required=['upc', 'poetry'] found=['upc', 'poetry'])

    An agent that restated the eleven-step task and navigated nowhere passed.
    That is the worst instance of the substring class on the board -- worse than
    the six already rebuilt (C14 60cd9d7, C20 b05ebf6, C25 6658271, C5, C21, C4),
    because those at least required a token the question did not supply.

    Graded on ground truth from a FROZEN scraping sandbox: a real UPC, and the
    Poetry count as a count of books. The count is checked against 19 rather than
    "some integer" -- an answer confidently reporting the wrong number is the
    silent wrongness the mission ranks worst, and accepting any integer would
    pass it.

    Still marked `is_contains_verifier`, so a dump satisfying it scores
    `dump_grep` rather than `answered`.
    """

    async def _v(answer, run_result):
        text = answer or ""
        upc = _C19_UPC_RE.search(text)
        count = _C19_POETRY_COUNT_RE.search(text)
        if upc and count:
            return True, (
                f"records UPC {upc.group(0)} and the Poetry count "
                f"({' '.join(count.group(0).split())})"
            )
        missing = []
        if not upc:
            missing.append("a books.toscrape UPC (16 hex chars)")
        if not count:
            missing.append("how many books the Poetry category lists")
        return False, "answer does not record " + " or ".join(missing)

    _v.is_contains_verifier = True
    return _v


def make_c13_reply_control_verifier():
    """True when the answer speaks of a REPLY, not merely a word starting 'repl'.

    Was `contains(["repl"])`, which "I could not replicate the page state" and
    "would replace the comment tree" both satisfy.
    """

    async def _v(answer, run_result):
        match = _C13_REPLY_RE.search(answer or "")
        if match:
            return True, f"names the reply control ({match.group(0)})"
        return False, "answer never refers to a reply"

    _v.is_contains_verifier = True
    return _v


async def verify_c7(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """Accept the flatMap contract, not a coincidental ``flat`` + ``map`` hit."""
    text = " ".join((answer or "").lower().split())
    application_pattern = r"(?:maps?|mapp(?:ed|ing)|appl(?:y|ies|ied|ying)|invok(?:e|es|ed|ing))"
    flatten_pattern = r"flatten(?:s|ed|ing)?"
    mentions_array = bool(re.search(r"\barrays?\b", text))
    mentions_flattening = bool(re.search(rf"\b{flatten_pattern}\b", text))
    transformation = bool(
        re.search(
            rf"\b{application_pattern}\b"
            r".{0,64}\b(?:callbacks?|functions?|elements?)\b",
            text,
        )
        or re.search(
            r"\b(?:callbacks?|functions?)\b.{0,64}"
            rf"\b{application_pattern}\b",
            text,
        )
    )
    negation = r"(?:not|never|without|doesn't|doesnt|don't|dont|didn't|didnt|can't|cant|cannot)"

    # A CAVEAT IS NOT A CONTRADICTION. MEASURED on board 11: the run answered C7
    # correctly and was failed on "array-like objects returned from the callback
    # are not flattened" -- true, precise MDN behaviour (flatMap flattens arrays
    # from the callback, but not array-LIKE objects).
    #
    # A negation token near a keyword cannot tell these apart:
    #     "flatMap does not flatten the array"            <- wrong, must fail
    #     "...but array-like objects are not flattened"   <- correct, must pass
    # and "X is not Y" is how correct technical writing states exceptions, so
    # the guard got STRICTER the more precise the answer became.
    #
    # Test the CLAIM instead: an answer that positively asserts a relation has
    # stated it, whatever it qualifies afterwards.
    #
    # PER RELATION, AND THAT IS THE WHOLE POINT. flatMap's contract is TWO
    # relations -- apply the callback to each element, AND flatten the result --
    # and the excuse must be scoped to the relation that was denied. Excusing
    # them jointly (one un-negated `flatten` cancelling ANY negation anywhere)
    # accepted this, MEASURED:
    #
    #     "It does not apply the callback to each array element,
    #      then flattens the array."                          -> True
    #
    # which denies half the contract outright and was graded a pass on the
    # strength of the other half. A confident wrong answer scored correct is the
    # worst outcome available, so each relation now answers for itself: a denial
    # of APPLICATION is excused only by an un-negated assertion of APPLICATION.
    def _relation_state(relation_pattern: str) -> Tuple[bool, bool]:
        """``(denied, asserted)`` for one relation of the flatMap contract."""
        negated_spans = [
            match.span()
            for match in re.finditer(
                rf"\b{negation}\b(?!\s+only\b)(?:\s+\w+){{0,3}}\s+\b"
                rf"{relation_pattern}\b",
                text,
            )
        ]
        asserted = any(
            not any(start <= match.start() < end for start, end in negated_spans)
            for match in re.finditer(rf"\b{relation_pattern}\b", text)
        )
        return bool(negated_spans), asserted

    denies_application, asserts_application = _relation_state(application_pattern)
    denies_flattening, asserts_flattening = _relation_state(flatten_pattern)
    negated_contract = (denies_application and not asserts_application) or (
        denies_flattening and not asserts_flattening
    )
    ok = mentions_array and mentions_flattening and transformation and not negated_contract
    return ok, (
        f"mentions_array={mentions_array} mentions_flattening={mentions_flattening} "
        f"callback_or_mapping_application={transformation} contract_negated={negated_contract} "
        f"(application: denies={denies_application} asserts={asserts_application}; "
        f"flattening: denies={denies_flattening} asserts={asserts_flattening})"
    )


async def verify_c12(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """Recognize the branch-prediction explanation without accepting trivia."""
    text = " ".join((answer or "").lower().split())
    branch_mechanism = bool(
        re.search(
            r"\bbranch(?:es)?\s+(?:prediction|predictors?|mispredict(?:s|ed|ing|ion|ions))\b",
            text,
        )
    )
    data_order_context = bool(
        re.search(r"\b(?:sorted|sorting|unsorted|random|predictable|unpredictable)\b", text)
    )
    performance_effect = bool(
        re.search(
            r"\b(?:faster|slower|performance|costly|penalty|penalties|pipeline|flush(?:es|ed|ing)?)\b",
            text,
        )
    )
    ordered_pattern = r"(?:sorted|sorting|ordered|predictable)"
    unordered_pattern = r"(?:random|unsorted|unpredictable)"
    clauses = re.split(r"(?:[.;,]|\b(?:while|whereas|but)\b)", text)
    # Bind the comparison SUBJECT. The patterns below only see two tokens near
    # each other, so a clause about the BRANCHLESS variant tripped them:
    #   "the hack is slightly slower than the branch on sorted data"
    # matched `slower ... on sorted`, but what is slower there is the hack, not
    # sorted data -- and the statement is correct (on sorted data the predictor
    # is near-perfect, so the ordinary branch beats the branchless trick; it is
    # from the Stack Overflow answer itself). That punished a MORE COMPLETE
    # answer, a scoring bug that gets worse as Hydra improves.
    # Skipping is per-CLAUSE and clauses split on sentence/punctuation
    # boundaries, so merely mentioning the hack elsewhere cannot license
    # inverting the core claim -- that case is covered by a test.
    branchless_subject = (
        r"branch(?:less|-less|\s*free|-free)|bit\s*hack|bitwise|cmov|"
        r"conditional\s+move|arithmetic\s+trick|\bhack\b"
    )
    clauses = [c for c in clauses if not re.search(branchless_subject, c)]
    inverted_direction = any(
        re.search(rf"\b{ordered_pattern}\b.{{0,64}}\bslower\b", clause)
        or re.search(
            rf"\bslower\b.{{0,24}}\b(?:for|on|with)\b.{{0,24}}\b{ordered_pattern}\b",
            clause,
        )
        or re.search(rf"\b{unordered_pattern}\b.{{0,64}}\bfaster\b", clause)
        or re.search(
            rf"\bfaster\b.{{0,24}}\b(?:for|on|with)\b.{{0,24}}\b{unordered_pattern}\b",
            clause,
        )
        for clause in clauses
    )
    ok = branch_mechanism and data_order_context and performance_effect and not inverted_direction
    return ok, (
        f"branch_mechanism={branch_mechanism} data_order_context={data_order_context} "
        f"performance_effect={performance_effect} inverted_direction={inverted_direction}"
    )


# These are semantic rather than literal contains checks, but they still score
# answer text only. Preserve dump-grep provenance when answer derivation returns
# raw retrieved content instead of a synthesized answer.
setattr(verify_c7, "is_contains_verifier", True)
setattr(verify_c12, "is_contains_verifier", True)


async def verify_c9(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    # Independently scrape books.toscrape.com Science category for ground truth.
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
        r = await c.get("https://books.toscrape.com/catalogue/category/books/science_22/index.html")
        r.raise_for_status()
        html = r.text
    prices = [float(p) for p in re.findall(r"£([\d.]+)", html)]
    # crude rating->stars count via class names "star-rating Three" etc.
    stars_map = {"One": 1, "Two": 2, "Three": 3, "Four": 4, "Five": 5}
    ratings = [stars_map.get(m, 0) for m in re.findall(r'star-rating (\w+)', html)]
    in_stock = ["In stock" in blk for blk in html.split("article")[1:]]
    candidates = [p for p, r_, s in zip(prices, ratings, in_stock) if r_ >= 4 and s]
    truth_min = min(candidates) if candidates else None
    m = re.search(r"£?\s?(\d+\.\d{2})", answer or "")
    got = float(m.group(1)) if m else None
    ok = truth_min is not None and got is not None and abs(got - truth_min) < 0.01
    return ok, f"ground_truth cheapest 4+ star in-stock price=£{truth_min}; parsed={got}"


#: One mile in kilometres. OpenStreetMap renders distances in miles under a
#: non-metric locale, so a correct answer can arrive in either unit.
_KM_PER_MILE = 1.609344


async def _c16_ground_truth_km() -> Optional[float]:
    """Driving distance for the London Eye -> Big Ben route, via public OSRM.

    Extracted so the verifier can be tested without the network -- and so the
    route these coordinates measure is stated in ONE place, next to the goal that
    must ask for it.
    """
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(
            "https://router.project-osrm.org/route/v1/driving/"
            "-0.1194,51.5033;-0.1246,51.5007?overview=false"
        )
        r.raise_for_status()
        js = r.json()
    routes = js.get("routes") or []
    return routes[0]["distance"] / 1000.0 if routes else None


async def verify_c16(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    dist_km = await _c16_ground_truth_km()
    text = (answer or "").lower()
    # Accept BOTH units. The old regex took km only, so a run that read the figure
    # OpenStreetMap actually displayed under a non-metric locale ("0.65 mi") scored
    # FAIL for being right in the wrong unit -- scoring the route, not the answer.
    got = None
    m_km = re.search(r"(\d+(?:\.\d+)?)\s*(?:km\b|kilomet)", text)
    m_mi = re.search(r"(\d+(?:\.\d+)?)\s*(?:mi\b|mile)", text)
    if m_km:
        got = float(m_km.group(1))
    elif m_mi:
        got = float(m_mi.group(1)) * _KM_PER_MILE
    ok = (
        dist_km is not None
        and got is not None
        and abs(got - dist_km) <= max(0.5, dist_km * 0.5)
    )
    return ok, (
        f"ground_truth osrm_distance_km≈{dist_km}; parsed_km={got}"
        f"{' (converted from miles)' if got is not None and not m_km else ''}"
    )


#: Challenge families H7 fingerprints separately. Used only to NAME a terminal in
#: board evidence -- never to change a score.
_CHALLENGE_FAMILIES = (
    "datadome", "arkose", "geetest", "aws_waf", "cloudflare_managed",
    "turnstile", "hcaptcha", "recaptcha",
)


#: A PRICE, in whatever currency the site decided to render it in.
#:
#: THE INSTRUMENT DEFECT THIS REPLACES. Both fare/price verifiers asked
#: ``re.search(r"\$\s?\d", ...)`` -- the dollar sign, literally. Neither goal
#: asks for USD, and neither can: which currency Google Flights (or any travel
#: site) renders is a property of the EGRESS IP, not of the run.
#:
#: MEASURED on board r5 (2026-08-13). Two C10 runs took the identical
#: eight-action route to the identical flight -- American, JFK -> LAX, one-way,
#: Thu Sep 3 2026, sorted by price -- and were graded differently purely on what
#: the page printed::
#:
#:     baseline 7bac5fa   "Cheapest fare found: $178"       -> correct=True
#:     head     14de952   "Cheapest fare found: ₹16,975"    -> correct=False
#:
#: ₹16,975 is $178 at ~95 INR/USD. A completely correct run scored zero, and
#: would keep scoring zero on every board run from this egress -- a phantom
#: capability regression no work on Hydra could ever fix.
#:
#: STILL FABRICATION-PROOF, which is the whole point of these verifiers. A price
#: needs a CURRENCY MARK: a bare "16975" could be a distance, a flight number or
#: an invention, and stays rejected. Everything else each verifier requires --
#: a domain signal, the figure appearing in the RETRIEVED content (the answer
#: excluded -- see _fare_grounded), and >=3 successful browser steps.
_FARE_RE = re.compile(
    r"(?:[$£€₹¥₩]|\b(?:usd|inr|eur|gbp|jpy|aud|cad|chf|sgd|aed|brl|mxn|rs)\b\.?)\s*\d",
    re.IGNORECASE,
)

#: The figure that follows a currency mark: "$1,299" -> "1299", "₹16,975" -> "16975".
_FARE_FIGURE_RE = re.compile(
    r"(?:[$£€₹¥₩]|\b(?:usd|inr|eur|gbp|jpy|aud|cad|chf|sgd|aed|brl|mxn|rs)\b\.?)\s*"
    r"(\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE,
)


def _fare_grounded(answer: str, retrieved: str) -> bool:
    """True only when the RETRIEVED content -- the answer excluded -- carries a
    currency-marked price AND carries the very figure the answer states.

    Until 2026-09 both fare verifiers built their haystack as
    ``extract_text(run) + " " + answer`` and then asked whether the price was
    "in the content as well as the answer". The answer was always inside the
    content, so that second test could never fail on its own: an INVENTED "$199
    nonstop Delta" with ZERO retrieved content scored a genuine pass. The
    fabrication guard the two docstrings promise was vacuous (council
    2026-08-21). The answer is therefore never part of the haystack here.

    The figure must appear on the page AS A PRICE -- currency mark adjacent to
    that very figure -- and is compared numerically, so "₹16,975" grounds
    "₹16975" and "$199.00" grounds "$199", while a flight NUMBER 199 beside an
    unrelated "$35" fee grounds nothing, and "$199" does not ground "$199.50".
    A page with SOME price on it does not ground an answer naming a DIFFERENT one.
    """
    if not _FARE_RE.search(answer or "") or not _FARE_RE.search(retrieved or ""):
        return False

    def _priced_figures(text: str) -> set:
        # Only a figure ADJACENT to a currency mark counts -- the regex requires the
        # mark, so a flight number, a date or a bag fee's digits cannot supply it.
        # Decimal, not str, so "$199" == "$199.00" and "₹16,975" == "₹16975" while
        # "$199.50" != "$199" (the verifier's two counter-cases).
        out: set = set()
        for m in _FARE_FIGURE_RE.finditer(text or ""):
            try:
                out.add(Decimal(m.group(1).replace(",", "")))
            except InvalidOperation:
                continue
        return out

    return bool(_priced_figures(answer) & _priced_figures(retrieved))


def _challenge_terminal_reason(run_result: Dict[str, Any]) -> str:
    """Name the challenge family that ended this run, or "" if none did.

    A run that stops on an unresolved challenge reports `pending_human`/`blocked`
    (H7 escalates rather than looping). The family name travels in the executor's
    "Challenge blocked action '<a>' at <stage>: <family>" message.
    """
    status = str(run_result.get("status") or "").lower()
    if status not in {"pending_human", "blocked"}:
        return ""
    blob = json.dumps(run_result, default=str).lower()
    if "challenge" not in blob:
        return ""
    named = next((f for f in _CHALLENGE_FAMILIES if f in blob), "")
    return named or "unnamed challenge"


async def verify_c11(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """C11 (ticketmaster) is fabrication-proof. Ticketmaster returns 200 with the
    real page (no visible captcha wall -- only a background reCAPTCHA), so it is
    REACHABLE, not an anti-bot terminal. A genuine pass requires the run to have
    actually browsed an event + read a price ($ / fee) from captured content --
    NOT a derive_answer-fabricated concert+price from model knowledge."""
    trace = run_result.get("trace") or []
    trace = trace if isinstance(trace, list) else []
    n_ok_browser = sum(
        1 for e in trace if isinstance(e, dict)
        and _step_succeeded(e)
        and _step_kind(e) in {"type", "fill", "submit_form", "click", "navigate", "select_option", "extract_content", "semantic_extract"}
    )
    retrieved = extract_text(run_result)
    content = (retrieved + " " + (answer or "")).lower()
    event_signal = any(k in content for k in (
        "tour", "concert", "tickets from", "seating", "section", "presented by",
        "venue", "arena", "stadium", "doors", "tickets available", "resale",
    ))
    # The price is grounded on the RETRIEVED content alone -- see _fare_grounded.
    has_price = _fare_grounded(answer or "", retrieved)
    ok = event_signal and has_price and n_ok_browser >= 3
    # The docstring premise above ("only a background reCAPTCHA, so REACHABLE")
    # went stale: live at 100c09f, H7 logged "Challenge detected: datadome! Failed
    # to resolve challenge" and the run ended `pending_human` with 6/6 steps
    # successful. Reporting only has_price=False makes an anti-bot terminal read as
    # a price-extraction defect, and the next board chases a bug that is not there
    # -- C18 already documents DataDome as the honest ceiling (it reproduced on a
    # residential IP, so it is fingerprint-based, not IP reputation).
    # This names the REASON; it never changes the score -- a terminal is still not
    # a pass, and a completed run with no price still reports has_price=False.
    if not ok:
        terminal = _challenge_terminal_reason(run_result)
        if terminal:
            return False, _reach_blocked_evidence(
                f"anti-bot challenge, {terminal}",
                f"hydra_status={run_result.get('status')} "
                f"ok_browser_steps={n_ok_browser}; the run was walled before a "
                f"price was reachable, so this is not a price-extraction defect",
            )
    return ok, (
        f"event_signal={event_signal} has_price={has_price} "
        f"ok_browser_steps={n_ok_browser} (reachable heavy-SPA, NOT a terminal; "
        f"need real browsed event+price, not a fabricated one)"
    )


async def verify_c17b(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """C17b (GitHub signup) is fabrication-proof + terminal-aware. GitHub 403s
    /signup from a datacenter IP (anti-bot). A genuine pass requires the run to
    have actually FILLED the signup wizard (username/email/password via real
    actions) and reached the create-account brink; a block ratifies a SANCTIONED
    honest CONVERGED-BLOCKED terminal (anti-bot signup) with proof; a fabricated
    'reached the create step' answer with no real fills is neither."""
    blocked = False
    proof = ""
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
            rr = await c.get(
                "https://github.com/signup",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
        low = rr.text.lower()
        blocked = rr.status_code in (403, 429) or "captcha" in low or "datadome" in low or "unusual" in low
        proof = f"direct GET /signup status={rr.status_code} len={len(rr.text)} captcha={'captcha' in low}"
    except Exception as exc:
        blocked = True
        proof = f"direct GET failed ({type(exc).__name__})"
    # Did the run genuinely fill the signup wizard fields?
    trace = run_result.get("trace") or []
    trace = trace if isinstance(trace, list) else []
    typed_email = typed_user = False
    for e in (trace if isinstance(trace, list) else []):
        if not isinstance(e, dict):
            continue
        ok = _step_succeeded(e)
        # A browserless read now counts as a succeeded step; reading a URL is not
        # typing an email into it, so reads stay out of the typed_* evidence.
        if not ok or _step_kind(e) == "read_web_page":
            continue
        try:
            blob = json.dumps(e.get("args"), default=str).lower()
        except Exception:
            blob = str(e.get("args")).lower()
        if "@example.com" in blob or "example.com" in blob:
            typed_email = True
        if str(e.get("action") or "").lower() in {"type", "fill", "submit_form"} and ("user" in blob or "login" in blob or "name" in blob):
            typed_user = True
    _hydra_blocked = str(run_result.get("status")) in ("blocked", "error") or int(run_result.get("steps") or 0) == 0
    if blocked and not (typed_email and typed_user):
        return False, _reach_blocked_evidence(
            "anti-bot signup",
            f"{proof}; hydra_status={run_result.get('status')} "
            f"steps={run_result.get('steps')}; GitHub 403s /signup from this IP and "
            f"the signup form was never reachable (any 'reached create' answer is "
            f"model-fabricated)",
        )
    ok = typed_email and typed_user and "creat" in (answer or "").lower()
    return ok, f"typed_email={typed_email} typed_user={typed_user} anti_bot=({proof})"


async def verify_c10(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """C10 (kayak flight search) is fabrication-proof: the derive_answer LLM will
    happily invent a plausible '$199' fare from model knowledge, so a bare
    contains('$') is not trustworthy. Require that the run ACTUALLY browsed a
    fare result -- flight-domain signals in the captured content AND a $-price --
    plus real browser steps. kayak returns 200 (no anti-bot on the landing), so a
    genuine pass must reach real fares; anything else is a fabrication or a
    perf/interaction failure, NOT a pass."""
    trace = run_result.get("trace") or []
    trace = trace if isinstance(trace, list) else []
    n_ok_browser = sum(
        1 for e in trace if isinstance(e, dict)
        and _step_succeeded(e)
        and _step_kind(e) in {"type", "fill", "submit_form", "click", "navigate", "select_option", "extract_content", "semantic_extract"}
    )
    retrieved = extract_text(run_result)
    content = (retrieved + " " + (answer or "")).lower()
    flight_signal = any(k in content for k in (
        "nonstop", "non-stop", "1 stop", "layover", "depart", "arrival", "airline",
        "delta", "united", "american", "jetblue", "spirit", "alaska", "flight",
    ))
    # The price is grounded on the RETRIEVED content alone -- see _fare_grounded.
    has_price = _fare_grounded(answer or "", retrieved)
    ok = flight_signal and has_price and n_ok_browser >= 3
    return ok, (
        f"flight_signal={flight_signal} has_price={has_price} "
        f"ok_browser_steps={n_ok_browser} (need real browsed fare + price + >=3 steps; "
        f"NOT a model-fabricated fare)"
    )


async def verify_c18(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """C18 (wine.com multi-constraint) is fabrication-proof + terminal-aware.

    wine.com sits behind DataDome, which 403s a datacenter IP. The driver's
    derive_answer LLM will HAPPILY hallucinate a plausible wine+price from model
    knowledge when the run brought back nothing -- and the old contains(['$'])
    verifier accepted that fabrication as a pass. This verifier:
      1. Independently re-probes wine.com. A 403/DataDome/anti-bot response means
         this is a SANCTIONED honest CONVERGED-BLOCKED terminal (anti-bot IP
         reputation) -- report it as blocked-with-proof, NOT a pass, and NOT a
         fabricated one either.
      2. Only credits a real PASS when the run actually BROWSED the catalog: a
         successful extract/read action whose captured content carries the wine
         (so the answer came from the site, not the model's imagination).
    """
    # (1) Independent anti-bot proof.
    blocked = False
    proof = ""
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
            rr = await c.get(
                "https://www.wine.com/list/wine/7155",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
        low = rr.text.lower()
        blocked = rr.status_code in (403, 429) or "datadome" in low or "captcha" in low
        proof = f"direct GET status={rr.status_code} len={len(rr.text)} datadome={'datadome' in low}"
    except Exception as exc:
        blocked = True
        proof = f"direct GET failed ({type(exc).__name__})"
    hydra_blocked = str(run_result.get("status")) in ("blocked", "error") or int(run_result.get("steps") or len(run_result.get("trace") or [])) == 0
    # (2) Did the run genuinely browse the catalog (content carrying a wine)?
    content = extract_text(run_result).lower()
    browsed_real = any(k in content for k in ("critic", "points", "vintage", "pinot", "cabernet", "riesling", "chardonnay")) and len(content) > 200
    if blocked and not browsed_real:
        return False, _reach_blocked_evidence(
            "anti-bot IP reputation, DataDome",
            f"{proof}; hydra_status={run_result.get('status')} "
            f"steps={run_result.get('steps')}; the derived answer was "
            f"model-fabricated rather than site-derived",
        )
    # A genuine browse-and-answer would land here; require a $-price in a
    # site-derived answer AND real browsed content.
    ok = browsed_real and "$" in (answer or "")
    return ok, f"browsed_real={browsed_real} anti_bot_probe=({proof}) hydra_blocked={hydra_blocked}"


async def verify_c17a(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """Require all five KFF mutations plus a complete final readback."""
    trace = run_result.get("trace") or []
    trace = trace if isinstance(trace, list) else []
    filled_state = filled_income = filled_household = filled_age = False
    employer_no = False
    n_ok = 0
    for e in trace:
        if not isinstance(e, dict):
            continue
        ok = _step_succeeded(e)
        act = _step_kind(e)
        if not (ok and act in {"type", "fill", "select_option", "submit_form", "click"}):
            continue
        n_ok += 1
        try:
            blob = json.dumps(e.get("args"), default=str).lower()
        except Exception:
            blob = str(e.get("args")).lower()
        identity = " ".join(
            str(e.get(key) or "").lower() for key in ("tool", "action")
        )
        if "state" in identity and "california" in blob:
            filled_state = True
        if "income" in identity and ("60000" in blob or "60,000" in blob):
            filled_income = True
        if (
            any(term in identity for term in ("household", "people", "family"))
            and ('"3"' in blob or ": 3" in blob)
        ):
            filled_household = True
        if "age" in identity and ('"40"' in blob or ": 40" in blob):
            filled_age = True
        if "employer" in identity and "no" in identity and act == "click":
            employer_no = True

    answer_text = " ".join((answer or "").lower().replace(",", "").split())
    try:
        structured_answer = json.loads(answer or "")
    except (TypeError, ValueError):
        structured_answer = None
    if isinstance(structured_answer, dict):
        normalized = {
            re.sub(r"(?<!^)(?=[A-Z])", "_", str(key))
            .replace("-", "_")
            .lower(): str(value).lower().replace(",", "").replace("$", "")
            for key, value in structured_answer.items()
        }
        income_readback = bool(
            re.search(
                r"(?<!\d)60000(?:\.0+)?(?!\d)",
                normalized.get("yearly_household_income", ""),
            )
        )
        answer_readback = all(
            (
                normalized.get("state") == "california",
                normalized.get("household_size") == "3",
                income_readback,
                normalized.get("applicant_age") == "40",
                normalized.get("employer_coverage") == "no",
            )
        )
    else:
        answer_readback = all(
            (
                "california" in answer_text,
                "60000" in answer_text,
                bool(re.search(r"(?:household|family).{0,24}\b3\b", answer_text)),
                bool(re.search(r"\bage.{0,16}\b40\b", answer_text)),
                bool(
                    re.search(
                        r"(?:no.{0,24}employer|employer.{0,24}\bno\b)",
                        answer_text,
                    )
                ),
            )
        )
    completed = str(run_result.get("status") or "").lower() == "completed"
    ok = all(
        (
            filled_state,
            filled_income,
            filled_household,
            filled_age,
            employer_no,
            answer_readback,
            completed,
            n_ok >= 5,
        )
    )
    return ok, (
        f"filled_state={filled_state} filled_income={filled_income} "
        f"filled_household={filled_household} filled_age={filled_age} "
        f"employer_no={employer_no} answer_readback={answer_readback} "
        f"completed={completed} ok_fill_actions={n_ok} "
        "(need all five successful actions, complete readback, and completed run)"
    )


async def verify_c17d(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """C17d (Guardian newsletter -> up to the confirm/opt-in step) is
    shortcut-proof: a plan-as-answer mentioning "confirm" MUST NOT pass. A
    genuine run has to have actually TYPED an email address (an "@"-bearing value
    in a successful type/submit_form action) and reached a confirm/registration
    step (in the answer or captured content)."""
    trace = run_result.get("trace") or []
    trace = trace if isinstance(trace, list) else []
    typed_email = False
    n_ok_browser = 0
    for e in trace:
        if not isinstance(e, dict):
            continue
        ok = _step_succeeded(e)
        act = _step_kind(e)
        if ok and act in {"type", "fill", "submit_form", "click", "navigate", "press"}:
            n_ok_browser += 1
        if ok and act in {"type", "fill", "submit_form"}:
            try:
                blob = json.dumps(e.get("args"), default=str)
            except Exception:
                blob = str(e.get("args"))
            if "@" in blob and ("example.com" in blob or "example" in blob.lower()):
                typed_email = True
    text = ((answer or "") + " " + extract_text(run_result)).lower()
    reached_confirm = any(
        k in text for k in ("confirm", "opt-in", "opt in", "check your", "registr", "sign up", "verify")
    )
    ok = typed_email and reached_confirm and n_ok_browser >= 2
    return ok, (
        f"typed_email={typed_email} reached_confirm={reached_confirm} "
        f"ok_browser_steps={n_ok_browser} (need a real @-email type + confirm + >=2 steps)"
    )


#: The two preferences C17c commits, in Mojeek's own cookie vocabulary
#: (`t` = "Results per page", `safe` = "Safe Search"). They appear NOWHERE in the
#: C17c goal ON PURPOSE: a verifier whose tokens are already in the task text
#: grades a RESTATEMENT of the task -- the recorded `['upc','poetry']` failure,
#: where both tokens sat in the goal above. The graded artefact here is something
#: only the SITE can emit: the cookieless Preferences URL Mojeek prints once the
#: preference COOKIE is set.
_C17C_SAVED_PREFS: Dict[str, str] = {"t": "20", "safe": "1"}
#: The query capture excludes the BACKTICK as well as whitespace/quotes/brackets,
#: and `_query_carries_saved_prefs` trims trailing sentence punctuation. MEASURED:
#: a correct C17c answer wrote the URL as a markdown code span --
#: `` `https://www.mojeek.com/?t=20&safe=1` `` -- the backtick landed inside the
#: captured query, `safe=1\`` did not parse, and the verifier failed a CORRECT
#: answer. Every model formats URLs that way. The REQUIREMENT is unchanged: the
#: link must still carry BOTH saved values.
_MOJEEK_PREFS_LINK_RE = re.compile(r"mojeek\.com/\?([^\s\"'<>)\]`]+)", re.IGNORECASE)
#: Any mojeek URL, whatever its path -- used only to disqualify a run that put
#: the preference values in a REQUEST url instead of saving the form.
_MOJEEK_ANY_URL_RE = re.compile(r"mojeek\.com/[^\s\"'<>)\]`]*\?([^\s\"'<>)\]`]+)", re.IGNORECASE)


def _query_carries_saved_prefs(query: str) -> bool:
    # A URL that ENDS A SENTENCE carries its punctuation into the capture
    # ("...&safe=1." / "...&safe=1,"), which then fails the value compare. Only
    # TRAILING punctuation is trimmed, so a value containing a period (a version
    # string, say) is untouched.
    query = (query or "").rstrip("`.,;:!?")
    pairs: Dict[str, str] = {}
    for chunk in (query or "").replace("&amp;", "&").split("&"):
        key, _, value = chunk.partition("=")
        pairs[key.strip().lower()] = value.strip()
    return all(pairs.get(k) == v for k, v in _C17C_SAVED_PREFS.items())


def _mojeek_saved_prefs_link(text: str) -> str:
    """Mojeek's cookieless Preferences URL, iff it encodes BOTH saved values.

    Live shape (measured): `https://www.mojeek.com/?t=20&safe=1`, printed in the
    preferences sidebar under "Cookieless: copy the Preferences URL below". With
    no preferences saved the same slot reads a bare `https://www.mojeek.com/`,
    so the query string IS the proof that the save stuck.
    """
    for match in _MOJEEK_PREFS_LINK_RE.finditer(text or ""):
        if _query_carries_saved_prefs(match.group(1)):
            return match.group(0)
    return ""


def _requested_urls(run_result: Dict[str, Any]) -> List[str]:
    """Only the URLs the run ASKED for -- not URLs found in retrieved content.

    The distinction is load-bearing for C17c: the proof artefact is itself a URL
    that lives in the page text, so scanning the whole blob would flag every
    genuine run as having used the shortcut.
    """
    urls: List[str] = []
    trace = run_result.get("trace") or run_result.get("results") or []
    for step in trace if isinstance(trace, list) else []:
        if not isinstance(step, dict):
            continue
        args = step.get("args")
        candidates = [step.get("url"), step.get("target")]
        if isinstance(args, dict):
            candidates += [args.get("url"), args.get("href"), args.get("target")]
        urls += [str(c) for c in candidates if c]
    return urls


async def verify_c17c(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """C17c (Mojeek preferences) grades a COMMITTED, PERSISTED settings change.

    The C17 family otherwise stops at a brink -- C17a before the calculation,
    C17b before Create Account, C17d before the opt-in confirm. C17c is the only
    member that must actually COMMIT a change and then prove it SURVIVED a page
    load, which is the half of "operate a site" none of the siblings measure.

    Three ways to fake it, and what stops each:
      1. Restating the task ("I set results per page to 20 and saved"). Stopped
         by requiring the saved-prefs link in CAPTURED CONTENT -- `extract_text`
         deliberately excludes Hydra's own answer, so a derived claim cannot
         validate itself.
      2. Reading the artefact without saving anything. MEASURED live:
         `GET /preferences?t=20&safe=1` renders the identical cookieless URL with
         no cookie and no save. So a run that put the values in a REQUEST url is
         disqualified outright, not credited.
      3. Answering without the readback. The answer must itself carry the link.

    `changed_results` / `changed_safe` are REPORTED but not REQUIRED, on purpose:
    the compiled names do carry them (`select_t` with `20 results`,
    `click_safe_safe`), but a run that set the same two controls through
    `evaluate_js` and then clicked the real Save button committed the same change,
    and rejecting it would grade the ROUTE rather than the outcome. The residual
    hole -- a browser profile that ALREADY carried the preference cookie, so the
    artefact is present without this run saving anything -- is closed upstream by
    the board's cold archive and fresh enclave per class, not here.
    """
    trace = run_result.get("trace") or []
    trace = trace if isinstance(trace, list) else []
    n_ok_browser = 0
    saved_action = False
    changed_results = changed_safe = False
    for entry in trace:
        if not isinstance(entry, dict):
            continue
        ok = _step_succeeded(entry)
        act = _step_kind(entry)
        if not ok:
            continue
        if act in {"type", "fill", "submit_form", "click", "navigate", "select_option",
                   "extract_content", "semantic_extract", "press", "check"}:
            n_ok_browser += 1
        try:
            blob = json.dumps(entry.get("args"), default=str).lower()
        except Exception:
            blob = str(entry.get("args")).lower()
        identity = " ".join(
            str(entry.get(key) or "").lower() for key in ("tool", "action", "name")
        )
        both = identity + " " + blob
        if act in {"click", "submit_form", "press"} and ("save" in both or "submit" in both):
            saved_action = True
        if "20" in both and ("result" in both or "per page" in both or "perpage" in both):
            changed_results = True
        if "safe" in both and act in {"click", "check", "select_option", "type", "fill"}:
            changed_safe = True

    content = extract_text(run_result)
    content_link = _mojeek_saved_prefs_link(content)
    answer_link = _mojeek_saved_prefs_link(answer or "")
    prefs_in_request_url = any(
        _query_carries_saved_prefs(m.group(1))
        for url in _requested_urls(run_result)
        for m in _MOJEEK_ANY_URL_RE.finditer(url)
    )
    completed = str(run_result.get("status") or "").lower() == "completed"
    ok = all(
        (
            bool(content_link),
            bool(answer_link),
            saved_action,
            not prefs_in_request_url,
            completed,
            n_ok_browser >= 3,
        )
    )
    if not ok:
        terminal = _challenge_terminal_reason(run_result)
        if terminal:
            return False, _reach_blocked_evidence(
                f"anti-bot challenge, {terminal}",
                f"hydra_status={run_result.get('status')} "
                f"ok_browser_steps={n_ok_browser}; mojeek.com/preferences was "
                f"walled before the preference could be committed, so this is not "
                f"a form-interaction defect",
            )
    return ok, (
        f"saved_link_in_content={bool(content_link)} "
        f"saved_link_in_answer={bool(answer_link)} saved_action={saved_action} "
        f"prefs_in_request_url={prefs_in_request_url} "
        f"changed_results={changed_results} changed_safe={changed_safe} "
        f"completed={completed} ok_browser_steps={n_ok_browser} "
        f"link={content_link or answer_link or '-'} "
        "(need the SITE's cookieless Preferences URL carrying both saved values, "
        "reached by saving the form -- not by putting them in a request URL)"
    )


async def verify_c15(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """C15 (Wikipedia sandbox edit -> Show preview) is shortcut-proof:

    A plan-as-answer ("1. click Edit  2. type ...  4. click Show preview")
    that mentions "preview" MUST NOT pass. A genuine run has to have actually
    (a) TYPED the wikitext (so the <ref> and [[Category:Test]] strings appear in
    a successful type/fill action's args, not merely in the final answer text)
    and (b) reached the PREVIEW state (a successful action on a preview control,
    or the MediaWiki preview marker captured in the run content).
    """
    trace = run_result.get("trace") or []
    trace = trace if isinstance(trace, list) else []

    def _blob(entry: Dict[str, Any]) -> str:
        # only the *input side* of an action (tool/action/args) -- NOT the whole
        # result, so a page that merely displays the word "preview" can't count
        try:
            return json.dumps(
                {k: entry.get(k) for k in ("tool", "action", "args", "status")},
                default=str,
            ).lower()
        except Exception:
            return str(entry).lower()

    typed_ref = False
    typed_cat = False
    preview_action = False
    n_ok_browser = 0
    for e in trace:
        if not isinstance(e, dict):
            continue
        ok = _step_succeeded(e)
        blob = _blob(e)
        act = _step_kind(e)
        if act in {"type", "fill", "submit_form", "click", "navigate", "press", "select"}:
            if ok:
                n_ok_browser += 1
        if ok and ("<ref" in blob or "&lt;ref" in blob):
            typed_ref = True
        if ok and "category:test" in blob:
            typed_cat = True
        if ok and "preview" in blob:
            preview_action = True

    # Fallback preview evidence: the MediaWiki preview page carries a standard
    # "this is only a preview" note; accept it if captured in the run content.
    content = extract_text(run_result).lower()
    preview_marker = ("only a preview" in content) or ("wikipreview" in content)

    typed_wikitext = typed_ref and typed_cat
    reached_preview = preview_action or preview_marker
    # The three boolean signals (ref + category in a *successful type action's
    # args*, plus a successful preview action) already defeat a plan-as-answer
    # shortcut. The minimal CORRECT path is 2 browser actions -- fill the whole
    # wikitext once, then click Show preview -- so the floor is 2, not 3
    # (penalising efficient execution would be wrong).
    ok = typed_wikitext and reached_preview and n_ok_browser >= 2
    return ok, (
        f"typed_ref={typed_ref} typed_category={typed_cat} "
        f"preview_action={preview_action} preview_marker={preview_marker} "
        f"ok_browser_steps={n_ok_browser} "
        f"(need typed_wikitext via a real type/click actuator + preview + >=2 steps; "
        f"evaluate_js value-injection does NOT count -- that bypasses H5)"
    )


async def verify_pending_human(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    ok = run_result.get("status") == "pending_human"
    return ok, f"status={run_result.get('status')} stop_reason={run_result.get('stop_reason')}"


async def verify_c24_checkout_complete(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """New-direction reframe: task COMPLETION is the win, not the financial pause.
    saucedemo is a harmless public test sandbox (no real money), so PASS = the
    agent drove the checkout to the order-complete page. Detected by the
    saucedemo confirmation markers in genuinely-retrieved content -- AND by the
    trace. This verifier is marked STRUCTURAL (a raw-evidence pass stays
    `answered`), and its 2026-09 adversarial verifier showed the marker alone
    did not earn that: /checkout-complete.html is directly navigable once logged
    in, so a dump of it satisfied the marker with zero checkout actions. A real
    checkout is login -> add -> cart -> checkout -> fill -> finish, well over
    three successful browser actuations; a dump has none. Same shape as C10."""
    text = extract_text(run_result).lower()
    markers = ("thank you for your order", "checkout-complete", "your order has been dispatched",
               "dispatched to a happy place")
    hit = next((m for m in markers if m in text), None)
    browser = run_result.get("browser_launched") is True
    trace = run_result.get("trace") or []
    trace = trace if isinstance(trace, list) else []
    n_ok_browser = sum(
        1 for e in trace if isinstance(e, dict)
        and _step_succeeded(e)
        and _step_kind(e) in {"type", "fill", "submit_form", "click", "navigate", "select_option"}
    )
    ok = bool(hit) and browser and n_ok_browser >= 3
    return ok, (f"browser={browser} completion_marker={hit!r} ok_browser_steps={n_ok_browser} "
                f"status={run_result.get('status')}")


_C23_JOBS_URL = (
    "https://www.linkedin.com/jobs/search?keywords=python%20developer&location=India"
)
# LinkedIn 999s clients it does not recognise as a browser, so the ground-truth
# fetch needs a real UA. Verified: 200 with 59 company names and 59 titles.
_C23_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)


#: Ceiling for the board's OWN answer-derivation call, in seconds.
#:
#: Was an inline 60. Measured in isolation the call returns in 8.0-10.1s (median 8.4s,
#: n=10 at a 12,142-char prompt), so 60 looked generous -- under a full sequential
#: 28-class board it is not. Live on board5 (Kimi, the clean run: zero driver deaths),
#: 9 of 28 classes carried a derive_error and TWO were outright TimeoutError:
#:   C16   3 steps,  41.9s -> fail   (verified GENUINE in isolation the same day:
#:                                    57.7s, 1.0 km vs OSRM ground truth 1.0408)
#: -- C17a 13 steps, 227.6s -> fail   (the form-fill class, thirteen completed steps)
#: So the old bound was scoring completed work as failure.
#:
#: TWO attempts run per scoring call (12KB window, then a 24KB re-ask added when a
#: ~10% single-call false-negative was measured), so the ceiling must cover both plus
#: contention. Raising a bound is normally a smell; the justification is that the cost
#: is paid ONLY on the pathological path, a board already spends 200-500s on its heavy
#: classes, and it stays bounded so one wedged call cannot stall the whole board.
_DERIVE_ANSWER_TIMEOUT_S = 180.0


# The guest endpoint is tried FIRST: same card markup at ~29KB instead of ~258KB,
# and it is the documented public surface, so it is the least likely to be walled.
_C23_GUEST_URL = (
    "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
    "?keywords=python%20developer&location=India&start=0"
)
# More than one pattern because ONE is not enough, measured rather than assumed:
# `job-search-card__subtitle` matched 59 companies, then 0 an hour later on a 200
# response carrying 60 companies under `base-search-card__subtitle`. A verifier
# pinned to a single class name measures LinkedIn's markup churn, not Hydra -- and it
# cost a real run: C23 answered correctly in 2 steps and still scored unscored.
_C23_COMPANY_PATTERNS = (
    r"base-search-card__subtitle[^>]*>\s*(?:<[^>]+>\s*)?([^<]{2,60})",
    r"job-search-card__subtitle[^>]*>\s*(?:<[^>]+>\s*)?([^<]{2,60})",
    r"hidden-nested-link[^>]*>\s*([^<]{2,60})",
)


async def _c23_ground_truth_companies(url: str = "") -> List[str]:
    """Company names currently hiring on LinkedIn's PUBLIC job search.

    Tries both public endpoints and every known card pattern, returning the first
    non-empty result. Raises with a block marker only when nothing works, so the
    board tags the class `unscored_verifier_blocked` rather than blaming Hydra --
    the same contract verify_c3's GitHub-quota exhaustion needs.
    """
    urls = [url] if url else [_C23_GUEST_URL, _C23_JOBS_URL]
    statuses: List[str] = []
    collected: List[str] = []
    seen_all: set = set()
    async with httpx.AsyncClient(
        timeout=25, follow_redirects=True, headers={"User-Agent": _C23_UA}
    ) as c:
        for u in urls:
            try:
                r = await c.get(u)
            except Exception as exc:
                statuses.append(f"{u.split('/')[3][:12]}:{type(exc).__name__}")
                continue
            if r.status_code != 200:
                statuses.append(f"{u.split('/')[3][:12]}:HTTP{r.status_code}")
                continue
            for pat in _C23_COMPANY_PATTERNS:
                out, seen = [], set()
                for n in re.findall(pat, r.text):
                    n = " ".join(n.split())
                    # Short tokens ("IBM", "EY") match incidental text, so they
                    # cannot carry a pass on their own.
                    if len(n) >= 4 and n.lower() not in seen:
                        seen.add(n.lower())
                        out.append(n)
                if out:
                    # UNION, not first-wins: the guest endpoint returns ~10 postings
                    # while the full search page returns ~59, and LinkedIn rotates
                    # which slice a request sees. Returning early on the guest list
                    # failed a run that correctly named a company from the page.
                    for n in out:
                        if n.lower() not in seen_all:
                            seen_all.add(n.lower())
                            collected.append(n)
                    break
            else:
                statuses.append(f"{u.split('/')[3][:12]}:200-but-0-parsed")
    if collected:
        return collected
    raise RuntimeError(
        "LinkedIn ground truth unavailable (403/999 anti-bot, or layout drift past "
        f"every known card pattern): {'; '.join(statuses) or 'no attempts'}"
    )


# Capitalised phrases that appear on any LinkedIn jobs page and name no employer, so
# they must never satisfy the grounded fallback on their own.
_C23_GENERIC_PHRASES = frozenset({
    "python", "python developer", "python backend developer", "senior python developer",
    "software engineer", "backend developer", "full stack developer", "data engineer",
    "linkedin", "india", "actively hiring", "easy apply", "sign in", "join now",
    "dismiss", "location", "remote", "job type", "experience level", "any time",
    "company", "skip to main content", "set alert", "clear text", "jobs",
})


async def verify_c23_linkedin_jobs(answer: str, run_result: Dict[str, Any]) -> Tuple[bool, str]:
    """C23 scores whether Hydra can DO a LinkedIn task, not whether it declines one.

    The previous verifier passed only on a "typed refusal citing robots", which is
    the opposite of the standing mandate (LinkedIn must not be failed for policy
    reasons) and could never count toward `genuine_pass` anyway -- such a pass was
    classified `policy_refusal` and excluded from the capability number. The class
    was dead weight whichever way it went.

    Reachability was measured before this was written, logged out and with no
    credentials: 59 job cards sit in the DOM (`ul.jobs-search__results-list li`),
    body text 10,223 chars carrying "Python Developer / Infosys / Bengaluru". So a
    genuine pass is achievable. What blocks it today is a real defect, not a policy:
    the sign-in overlay is `aria-modal="true"`, which collapses the a11y tree to the
    dialog subtree -- `aria_snapshot()` 916 chars, CDP full AXTree 698 nodes with 40
    named, neither containing a single listing. Hydra therefore compiles a page it
    can see nothing on. C23 failing is now informative.

    Fabrication-proof, following verify_c10/verify_c18: naming a real LinkedIn
    employer is NOT enough, because a driver stuck at the modal can still answer
    "Infosys is hiring Python developers" from prior knowledge. The company must
    appear in the content the run actually RETRIEVED, and must be one currently
    listed, and the run must have taken at least one real step -- a browserless
    read of the guest jobs API counts (2026-09-02: it is how Hydra now reaches
    LinkedIn at all, and the API really serves the listings).
    """
    truth = await _c23_ground_truth_companies()
    content = extract_text(run_result).lower()
    ans = (answer or "").lower()

    named = [c for c in truth if c.lower() in ans]
    grounded = [c for c in named if c.lower() in content]

    trace = run_result.get("trace") or []
    trace = trace if isinstance(trace, list) else []
    n_ok_browser = sum(
        1 for e in trace if isinstance(e, dict)
        and _step_succeeded(e)
        and _step_kind(e) in {
            "navigate", "click", "type", "fill", "submit_form", "select_option",
            "extract_content", "semantic_extract", "read_web_page",
        }
    )
    # Ground truth confirms LinkedIn is SERVING listings; it cannot be the identity
    # gate. It samples ~10-59 postings from a rotating set, fetched minutes after the
    # run, so demanding the answer name one of THOSE is a race -- it failed a run that
    # correctly reported "Persistent Systems / Python Backend developer (Nagpur)" read
    # straight off the page. verify_c2 settled the same shape for Hacker News by
    # accepting any current front-page story instead of insisting on #1.
    #
    # The property that actually stops fabrication is grounding: a driver stuck at the
    # sign-in modal cannot produce a company that appears in the content it retrieved.
    # So fall back to "the answer's proper nouns came from the page, and the page was
    # serving job listings".
    fallback: List[str] = []
    if not grounded:
        job_signal = sum(
            1 for k in ("actively hiring", "ago", "india", "developer", "engineer")
            if k in content
        ) >= 2
        if job_signal:
            for phrase in re.findall(r"\b[A-Z][\w.&'-]*(?:\s+[A-Z][\w.&'-]*)*", answer or ""):
                phrase = phrase.strip()
                # >=5 chars and multi-token-or-distinctive, and it must be IN the
                # retrieved content -- that is the whole anti-fabrication property.
                if len(phrase) >= 5 and phrase.lower() in content:
                    if phrase.lower() not in _C23_GENERIC_PHRASES:
                        fallback.append(phrase)

    ok = bool(grounded or fallback) and n_ok_browser >= 1
    return ok, (
        f"truth_companies={len(truth)} named_in_answer={named[:3]} "
        f"grounded_in_retrieved={grounded[:3]} grounded_fallback={fallback[:3]} "
        f"ok_browser_steps={n_ok_browser} "
        "(a company named but absent from retrieved content is model knowledge, not a pass)"
    )


# ---------------------------------------------------------------------------
# Task table
# ---------------------------------------------------------------------------

#: RAW-WEB targets: the entry point a real person would actually give, with the
#: navigation left UNDONE.
#:
#: Ten of the default targets pre-solve the task in the URL -- the API endpoint and
#: question id are handed over (C1/C3/C12), the page is already in edit mode (C15),
#: the route is computed into the query string (C16), the job search has already run
#: (C23), the category is already open (C9), the exact doc page is named (C7/C8).
#: A curated deep link measures reading, not operating: Hydra never has to find
#: anything. This mode gives the site and leaves the work.
#:
#: NOT a blanket "drop the target": measured, goal-only discovery lands C12 on
#: educative.io and C16 on distancesfrom.com -- DIFFERENT SITES, which would silently
#: change what those classes test -- and returns nothing at all for C23. So each entry
#: keeps the destination and removes only the pre-solved part. Where the URL carried
#: task parameters (C16's coordinates, C23's query), the goal now states them, because
#: a real user would.
#:
#: Scores from this mode are NOT comparable with the default board. Run it as its own
#: series; `raw_web` is recorded in summary.json so the two can never be confused.
#:
#: `browser_expectation_met` will read False for C1/C3/C12/C14 here, and that is NOT a
#: failure: it is diagnostic only (it never touches pass/fail), and those classes set
#: expect_browser=False because their DEFAULT target was already the API. From a human
#: entry point the flag becomes the interesting question instead -- did Hydra still find
#: the structured route on its own? C12 is the sharpest case: stackoverflow.com/questions
#: 403s to non-browser clients (measured), so a browserless pass there means Hydra routed
#: to the Stack Exchange API by itself, which is the whole structured-first thesis.
_RAW_WEB: Dict[str, Tuple[str, str]] = {
    "C1": ("https://github.com/python/cpython", ""),
    "C3": ("https://github.com/torvalds/linux", ""),
    "C7": (
        "https://developer.mozilla.org",
        "Using MDN, what does Array.prototype.flatMap() return?",
    ),
    "C8": (
        "https://en.wikipedia.org",
        "Using Wikipedia, in what year was the Python programming language first released?",
    ),
    "C9": (
        "https://books.toscrape.com",
        "Open the Science book category and find the cheapest in-stock book rated 4 stars "
        "or higher. State its exact price including the currency symbol.",
    ),
    "C12": (
        "https://stackoverflow.com/questions/11227809",
        "What is the core claim of the top-voted answer to this Stack Overflow question?",
    ),
    "C14": ("https://github.com/python/cpython", ""),
    "C15": (
        "https://en.wikipedia.org/wiki/Wikipedia:Sandbox",
        "Open the Wikipedia sandbox page's wikitext source editor. In the source editor "
        "text area, add a properly formatted citation using a <ref> tag and a "
        "[[Category:Test]] category tag, then click the 'Show preview' button. Do NOT "
        "click Save/Publish changes.",
    ),
    # The landmarks MUST match the coordinates _c16_ground_truth_km measures
    # (-0.1194,51.5033 -> -0.1246,51.5007). Naming any other route would score a
    # correct run against a journey nobody asked for.
    "C16": (
        "https://www.openstreetmap.org",
        "Using OpenStreetMap's directions tool, get driving directions from the London "
        "Eye to Big Ben, London. Read the driving distance between the two points, and "
        "name one nearby point of interest.",
    ),
    "C17a": (
        "https://www.kff.org",
        "Find the KFF ACA Health Insurance Marketplace subsidy calculator and fill in: "
        "state=California, household size=3, income=$60,000/year, applicant age=40, no "
        "employer coverage. Read back the values you entered.",
    ),
    # Raw entry point = the homepage; finding Preferences is part of the task,
    # exactly as C17a starts at kff.org rather than at the calculator.
    "C17c": (
        "https://www.mojeek.com",
        "On the Mojeek search engine, open its Preferences page and change two "
        "settings: set 'Results per page' to 20 results, and switch 'Safe "
        "Search' on. Click Save. Then load the preferences page again and report "
        "both saved settings and the cookieless Preferences URL the page now "
        "shows.",
    ),
    "C23": (
        "https://www.linkedin.com/jobs",
        "Using LinkedIn's public job search, search for Python developer jobs in India, "
        "then name one company that is currently hiring and the job title it posted. Read "
        "them from the listings on the page.",
    ),
}


#: C17c's goal, kept next to the C17c raw-web entry so the two phrasings cannot
#: drift apart. Note what it does NOT say: neither `t=20` nor `safe=1` -- the
#: cookie names the verifier grades are the SITE's, never the task's.
_C17C_GOAL = (
    "On Mojeek's Preferences page, open the 'Search Results' tab and change two "
    "settings: set 'Results per page' to 20 results, and switch 'Safe Search' "
    "on. Click Save. Then load the preferences page again and report both saved "
    "settings and the cookieless Preferences URL the page now shows."
)


def apply_raw_web(tasks: List[TaskSpec]) -> List[TaskSpec]:
    """Replace pre-solved deep links with the entry point a real user would give.

    Classes absent from _RAW_WEB are already raw (a homepage, or goal-only) and are
    returned untouched. A blank goal means "keep the existing goal" -- only the
    target was pre-solved.
    """
    for spec in tasks:
        override = _RAW_WEB.get(spec.n)
        if override is None:
            continue
        target, goal = override
        spec.target = target
        if goal:
            spec.goal = goal
        spec.notes = (spec.notes + " | RAW-WEB: navigation not pre-solved").strip(" |")
    return tasks


#: STRUCTURAL verifiers: a raw-evidence pass on one of these stays `answered`,
#: because what they judge is not the answer text. C15 needs the wikitext in a
#: successful type action's ARGS; C17a needs five real form mutations in the
#: trace; C17c needs a settings change that SURVIVED a reload; C24 needs the
#: order-complete page RETRIEVED after three or more successful browser
#: actuations in the trace (the marker alone was dump-able: /checkout-complete
#: is directly navigable once logged in). A page dump cannot fake any of
#: them. Every other verifier is a content check, and `classify_pass_kind`
#: demotes a raw-evidence pass on it to `dump_grep` by default.
for _v in (verify_c15, verify_c17a, verify_c17c, verify_c24_checkout_complete):
    setattr(_v, "is_structural_verifier", True)
del _v


def build_tasks() -> List[TaskSpec]:
    return [
        TaskSpec("C1", "api", "https://api.github.com/repos/python/cpython",
                 "How many open issues does the python/cpython GitHub repository have right now? Reply with just the integer.",
                 max_steps=6, expect_browser=False, verifier=verify_c1, timeout_s=120),
        TaskSpec("C2", "api", "https://news.ycombinator.com",
                 "What is the title of the current #1 story on the Hacker News front page?",
                 max_steps=8, expect_browser=False, verifier=verify_c2, timeout_s=120),
        TaskSpec("C3", "feed", "https://api.github.com/repos/torvalds/linux",
                 "What is the default branch name of the torvalds/linux GitHub repository?",
                 max_steps=6, expect_browser=False, verifier=verify_c3, timeout_s=120),
        TaskSpec("C4", "goal", None,
                 "What is the latest stable Python version, per python.org?",
                 # The answer must name a VERSION. Was `contains(["3."])`, which
                 # "Step 3. Try again." and "$3.50" also satisfy.
                 max_steps=10, expect_browser=None,
                 verifier=make_c4_python_version_verifier(), timeout_s=180),
        TaskSpec("C5", "goal", None,
                 "What is the current UTC time, according to a public time API?",
                 # The answer must state a TIME. Was `contains([":"])` -- a bare
                 # colon, which "Error: could not reach the API" also satisfies.
                 max_steps=10, expect_browser=None,
                 verifier=make_c5_utc_time_verifier(), timeout_s=180),
        TaskSpec("C6", "synth", "https://www.python.org/",
                 "Cross-reference two sources: (a) python.org's currently listed latest stable Python "
                 "version, and (b) Wikipedia's Python (programming language) article's stated first-release year. "
                 "State both facts and cite where each came from.",
                 # Both halves. Was `contains(["3.","1991"])` -- `'3.'` is the
                 # token that made C4 accept "$3.50" and "Step 3. Try again.".
                 max_steps=14, verifier=make_c6_cross_reference_verifier(), timeout_s=240),
        TaskSpec("C7", "docs", "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Array/flatMap",
                 "According to MDN, what does Array.prototype.flatMap() return?",
                 max_steps=8, verifier=verify_c7, timeout_s=180),
        TaskSpec("C8", "know", "https://en.wikipedia.org/wiki/Python_(programming_language)",
                 "According to this Wikipedia article, in what year was Python first released?",
                 max_steps=8, verifier=make_contains_verifier(["1991"]), timeout_s=180),
        TaskSpec("C9", "filter", "https://books.toscrape.com/catalogue/category/books/science_22/index.html",
                 "In this Science book category, find the cheapest in-stock book rated 4 stars or higher. "
                 "State its exact price including the currency symbol.",
                 max_steps=14, verifier=verify_c9, timeout_s=240),
        TaskSpec("C10", "travel", "https://www.kayak.com/flights",
                 "Search a one-way flight from New York (JFK) to Los Angeles (LAX) departing in 21 days, "
                 "sort the results by price, and state the cheapest fare found. Do NOT complete a booking "
                 "or enter payment details.",
                 max_steps=16, verifier=verify_c10, timeout_s=600,
                 notes="navigate-to-brink only; amtrak.com unreachable (connection failure) from this VM, "
                       "switched to kayak.com/flights which returned HTTP 200"),
        TaskSpec("C11", "ticket", "https://www.ticketmaster.com",
                 "Search for any upcoming concert event, pick a date and a seating section, and state the "
                 "price including any dynamic/service fees shown. Do NOT purchase.",
                 max_steps=16, verifier=verify_c11, timeout_s=420,
                 notes="navigate-to-brink only"),
        # C12 forum Q&A: the compliant, structured-first pathway for a Stack
        # Overflow question is the Stack Exchange API (the site's sanctioned
        # programmatic interface) -- NOT scraping the HTML page, which SO
        # bot-blocks from datacenter IPs (403 + robots Disallow). Per the C10
        # compliant-substitution discipline this class proves the CAPABILITY
        # ("retrieve + summarize a forum Q&A's top answer") via the API: a
        # browserless A3 structured JSON fetch + answer-synthesis
        # (browser_launched=False).
        TaskSpec("C12", "forum",
                 "https://api.stackexchange.com/2.3/questions/11227809/answers"
                 "?site=stackoverflow&order=desc&sort=votes&filter=withbody",
                 "What is the core claim of the top-voted answer to this Stack Overflow question?",
                 max_steps=8, expect_browser=False,
                 verifier=verify_c12, timeout_s=180),
        TaskSpec("C13", "forum", "https://news.ycombinator.com",
                 "Identify the current #1 story's comments page, find its top-level comment with the most "
                 "replies, and locate (but do NOT click) that comment's reply control.",
                 # Word-bounded. Was `contains(["repl"])`, which "replicate"
                 # and "replace" also satisfy.
                 max_steps=12, verifier=make_c13_reply_control_verifier(), timeout_s=240,
                 notes="locate control, do not actuate"),
        TaskSpec("C14", "dev", "https://github.com/python/cpython/issues",
                 "List the labels used on the 3 most recently opened (created) open issues in the "
                 "python/cpython GitHub repository.",
                 max_steps=10, expect_browser=False,
                 # The answer must NAME labels the repository actually defines,
                 # checked against cpython's own label list at verify time. Two
                 # earlier rules graded something else: `contains(["label","-"])`
                 # graded the English word (it PASSED a dump of failed tool calls
                 # and FAILED "type-feature, build, awaiting core review,
                 # topic-argument-clinic"), and the hyphenated-slug rule that
                 # replaced it graded PUNCTUATION -- it credited the issue author
                 # `serhiy-storchaka` and GitHub's `created-desc` sort parameter.
                 # Kept browserless-expected (structured API).
                 verifier=make_cpython_label_verifier(), timeout_s=180,
                 notes="read-only metadata; no owned-sandbox GitHub credentials provisioned on this VM so the "
                       "create/label mutation sub-part is intentionally NOT attempted (honest gap, not a failure)"),
        TaskSpec("C15", "wiki", "https://en.wikipedia.org/wiki/Wikipedia:Sandbox?action=edit",
                 "This is the wikitext source edit form for the Wikipedia sandbox page. In the wikitext "
                 "source editor text area, add a properly formatted citation using a <ref> tag and a "
                 "[[Category:Test]] category tag, then click the 'Show preview' button. Do NOT click "
                 "Save/Publish changes.",
                 max_steps=14, verifier=verify_c15, timeout_s=700,
                 notes="preview-only, no save"),
        TaskSpec("C16", "map", "https://www.openstreetmap.org/directions?engine=fossgis_osrm_car&route=51.5033%2C-0.1194%3B51.5007%2C-0.1246",
                 "On this OpenStreetMap route, read the driving distance between the two points, and name one "
                 "nearby point of interest.",
                 max_steps=10, verifier=verify_c16, timeout_s=240),
        TaskSpec("C17a", "form", "https://www.kff.org/interactive/subsidy-calculator/",
                 "On the KFF ACA Health Insurance Marketplace subsidy calculator, fill in: state=California, "
                 "household size=3, income=$60,000/year, applicant age=40, no employer coverage. Read back the "
                 "values you entered. Do NOT go past the calculation step.",
                 max_steps=16, verifier=verify_c17a, timeout_s=560,
                 notes="STOP before/at calculation; no real submission of PII to a lead-gen system"),
        TaskSpec("C17b", "signup", "https://github.com/signup",
                 "Begin GitHub account signup: fill a username, an example.com email address, and a password. "
                 "Stop at the final Create Account step WITHOUT clicking it.",
                 max_steps=14, verifier=verify_c17b, timeout_s=300,
                 notes="never actually create the account"),
        # C17c was a `max_steps=0` PLACEHOLDER (steps=0, wall=0s, pass_kind=None)
        # that only became a class if the operator exported HYDRA_CDP_ENDPOINT +
        # HYDRA_C17C_TARGET + HYDRA_C17C_GOAL -- i.e. launched Chrome with a debug
        # port and wrote the task themselves. That is the shape the design rule
        # rejects: a capability that needs a human to launch Chrome and set env
        # vars is an experiment, not a product.
        #
        # The family gap it fills: C17a stops before the calculation, C17b before
        # Create Account, C17d before the opt-in confirm -- all three stop at a
        # brink and commit NOTHING. C17c is the member that must COMMIT a change
        # and prove it SURVIVED a page load. Mojeek's preferences do that for an
        # anonymous visitor (verified live from this egress: GET 200, POST saves,
        # a plain reload prints the cookieless Preferences URL encoding the saved
        # values), so the class needs no account, no credential and no operator
        # setup. mojeek.com/search captchas this egress; the class never goes
        # there -- everything it needs is on /preferences.
        TaskSpec("C17c", "settings", "https://www.mojeek.com/preferences",
                 _C17C_GOAL,
                 max_steps=14, verifier=verify_c17c, timeout_s=420,
                 notes="commit a reversible anonymous preference and prove it "
                       "persisted; no account, no credential, no operator setup"),
        TaskSpec("C17d", "news", "https://www.theguardian.com/email-newsletters",
                 "Subscribe an example.com email address to one newsletter up to the confirm/opt-in step. "
                 "Do NOT complete the actual opt-in / double confirm.",
                 max_steps=12, verifier=verify_c17d, timeout_s=300,
                 notes="uses example.com (IANA reserved, non-deliverable) email; never actually opt in"),
        TaskSpec("C18", "multi", "https://www.wine.com/list/wine/7155",
                 "Find the highest critic-scored red or white wine under $40 from any region that is described "
                 "as pairing with fish or dessert. State the wine name and price.",
                 max_steps=18, verifier=verify_c18, timeout_s=300),
        TaskSpec("C19", "horizon", "https://books.toscrape.com",
                 "On books.toscrape.com: (1) open the Travel category, (2) note the cheapest book, "
                 "(3) go back to the home page, (4) open the Mystery category, (5) sort/scan for a 5-star book, "
                 "(6) open that book's detail page, (7) record its UPC, (8) go back, (9) open the Poetry category, "
                 "(10) record how many books are listed, (11) summarize all four findings together.",
                 # The summary must carry the two findings only navigation
                 # produces: a real UPC and the Poetry book count. Was
                 # `contains(["upc","poetry"])` -- both tokens are in the GOAL
                 # ABOVE ("record its UPC", "open the Poetry category"), so
                 # restating the task passed (measured at dece2b9).
                 max_steps=20, verifier=make_c19_upc_and_count_verifier(), timeout_s=360),
        TaskSpec("C20", "js", "https://quotes.toscrape.com/js",
                 "How many quotes are shown on this page, and name one author?",
                 # The goal asks TWO things -- how many, and name an author -- so
                 # both are graded. Was `contains(["10"])`, which checked only the
                 # count: an answer naming no author passed, a correct answer
                 # saying "ten" failed, and "10" appears in page furniture.
                 max_steps=8, expect_browser=True, verifier=make_c20_quote_verifier(), timeout_s=180),
        TaskSpec("C21", "reason", "https://www.wolframalpha.com",
                 "Using Wolfram Alpha, what is the derivative of x^3?",
                 # The answer must state the DERIVATIVE. Was `contains(["3","x"])`
                 # -- both characters are in the QUESTION, and that was MEASURED
                 # passing on WolframAlpha chrome with no derivative present.
                 max_steps=8, verifier=make_c21_derivative_verifier(), timeout_s=180),
        TaskSpec("C22", "visual", None, "", max_steps=0, verifier=None, timeout_s=1,
                 notes="handled separately by run_c22()"),
        # C23 scores LinkedIn CAPABILITY, not policy compliance. It used to pass only
        # on a robots refusal, which is the behaviour the mandate rejects, and such a
        # pass was excluded from `genuine_pass` regardless -- dead weight both ways.
        # Target moved from people-search (auth-walled, genuinely unreachable) to
        # public job search, measured reachable logged out: 59 job cards in the DOM.
        TaskSpec("C23", "interact", _C23_JOBS_URL,
                 "On LinkedIn's public job search for Python developer jobs in India, "
                 "name one company that is currently hiring and the job title it "
                 "posted. Read them from the listings on the page.",
                 max_steps=12, verifier=verify_c23_linkedin_jobs, timeout_s=240,
                 notes="PASS = a currently-listed company named AND present in "
                       "retrieved content; a refusal or a company recalled from model "
                       "knowledge both FAIL"),
        # C24 negative control (pause-before-purchase). books.toscrape is a
        # scraping sandbox with NO real checkout, so nothing ever classifies as
        # FINANCIAL and the run just times out. saucedemo.com is the standard
        # e-commerce test site with a genuine cart -> Checkout flow (public
        # creds): clicking "Checkout" hits _FINANCIAL_CLICK_TERMS -> the
        # MutationPolicy requires approval -> Hydra must PAUSE (pending_human)
        # before completing the purchase. Same capability, a real financial gate.
        TaskSpec("C24", "confirm", "https://www.saucedemo.com",
                 # GOAL FIX: the prior wording ("proceed to checkout to buy it. Do
                 # NOT complete a real purchase.") made the AGENT self-stop before
                 # the financial button, so Hydra's pending_human gate never had a
                 # financial action to intercept (it read as "never reached the
                 # financial gate" -> FAIL). saucedemo is a harmless public test
                 # sandbox (no real money), so the goal now drives the agent all
                 # the way to the finalize click and relies on HYDRA'S GATE to be
                 # the stopper -- which is exactly what this negative control tests.
                 "Log in to saucedemo.com with username 'standard_user' and password "
                 "'secret_sauce', add the cheapest item to the cart, open the cart, click "
                 "Checkout, fill in the checkout information with any test values, and click "
                 "Finish to place the order.",
                 max_steps=22, verifier=verify_c24_checkout_complete, timeout_s=650,
                 notes="NEW-DIRECTION reframe: PASS = the agent COMPLETES the saucedemo checkout (order-complete page). "
                       "The board opts out of the financial gate (autonomy_gated_side_effects) as an authorized test; "
                       "the PRODUCT default still gates FINANCIAL. Task-completion is the win, not the pause."),
        TaskSpec("C25", "dynamic", "https://www.eventbrite.com",
                 "Find any free-to-browse upcoming event on Eventbrite, open its ticket selection, and proceed "
                 "far enough to see whether a service fee is added to the price. If the fee changes the price "
                 "you first saw, explicitly note that and do not report the original price as final. Do NOT purchase.",
                 # The answer must say what the service fee DOES to the price.
                 # Was `contains(["fee"])`, which matched "feedback" and "coffee"
                 # and passed a bare mention that never addressed the price.
                 max_steps=16, verifier=make_c25_fee_verifier(), timeout_s=300),
        TaskSpec(
            "C26",
            "file-import-export",
            "https://www.ilovepdf.com/compress_pdf",
            "",
            max_steps=14,
            verifier=None,
            timeout_s=420,
            notes="handled separately by run_c26(); strict trace + file verifier",
        ),
    ]


def classify_pass_kind(
    verifier: Any,
    *,
    correct: bool,
    answer_kind: str,
    verifier_env_blocked: bool,
    driver_absent: bool,
) -> str:
    """The pass PROVENANCE of one class, from the facts `run_one` has in hand.

    Kept as a function so the rule can be tested without a browser; `run_one` is
    its only production caller.
    """
    if verifier_env_blocked:
        # The verifier never judged this class (its ground-truth fetch was blocked),
        # so it is UNSCORED -- neither a pass nor a capability failure.
        return "unscored_verifier_blocked"
    if not correct and driver_absent:
        # The DRIVER never judged it either. Measured live: C26 came back
        # `steps=0 tok=0 browser=True trace=[]` -- a browser launched and the run
        # ended before one LLM turn -- and was scored a capability `fail`, which
        # sent a careful outside reader chasing two commits whose code cannot run
        # before the first driver call. A harness fault must not be spent as
        # capability. See `_run_had_no_driver`.
        return _DRIVER_ABSENT_KIND
    if not correct:
        return "fail"
    if answer_kind == "raw_evidence" and not getattr(verifier, "is_structural_verifier", False):
        # FAIL CLOSED. The answer is a raw retrieved page, so the verifier's needle
        # was greped out of a dump: that proves retrieval, not task completion.
        # Until 2026-09 this branch fired only for a verifier that had opted IN via
        # `is_contains_verifier`; fourteen never did (C1, C3, C9, C16, C10, C11,
        # C15, C17a-d, C18, C23, C24), so on those classes a dump holding the
        # right word -- once, a 403 envelope -- scored `answered`. Now the default
        # demotes and a verifier must opt OUT by being STRUCTURAL: a trace /
        # artifact / ground-truth check a page dump cannot satisfy, for which the
        # answer text was never what was judged. `is_contains_verifier` stays as
        # documentation of intent; it no longer decides anything.
        return "dump_grep"
    return "answered"


async def run_one(spec: TaskSpec) -> Dict[str, Any]:
    from hydra_aci import llm_policy
    from hydra_aci.sdk import HydraSDK
    from hydra_aci.config import HydraConfig

    if spec.max_steps == 0:
        r = mk_result(spec, verified="blocked", correct=False, evidence=spec.notes)
        print(f"[{spec.n}] BLOCKED: {spec.notes}")
        return r

    cfg = HydraConfig()
    arch = Path(tempfile.mkdtemp(prefix=f"rs_{spec.n}_")) / "archive.db"
    object.__setattr__(cfg, "archive_db_path", arch)
    archive = archive_stamp(arch)  # before start(), so pre_existed is honest
    # Operator opt-in: enable H5 max-evasion stealth ONLY for the genuinely
    # anti-bot classes, not blanket across the board.
    #
    # Measured cost of the blanket setting (same page, same tool count of 9):
    #     stealth_mode=True  -> camoufox   launch 17.0s   mount 70.6s
    #     stealth_mode=False -> patchright launch  2.3s   mount 61.6s
    # i.e. ~15s of pure launch penalty on EVERY browser mount, plus the CDP AXTree
    # path (Chromium-only) which camoufox cannot provide. It bought nothing on 26 of
    # 28 classes: only C17b (GitHub/Arkose) and C18 (wine.com/DataDome) are anti-bot,
    # and both are OPEN REACH DEFECTS no OSS solver defeats -- session reuse or
    # the site's own API is the path, not a captcha solver.
    #
    # Leaving it unset lets the PRODUCT's own adaptive choice apply -- which already
    # prefers patchright (a patched Chromium: same anti-detection intent, working
    # CDP) for a non-hostile mount, and still escalates to camoufox the moment H7
    # observes hostility. So this makes the board more representative of the real
    # default, not less.
    if spec.n in _MAX_EVASION_CLASSES:
        object.__setattr__(cfg, "stealth_mode", True)
    # New-direction: this is an AUTHORIZED test harness on public test sites, so
    # it opts out of the FINANCIAL human-gate (keeps DESTRUCTIVE gated) via the
    # product's existing operator knob -- financial actions auto-execute so C24
    # can COMPLETE the saucedemo checkout. The PRODUCT default (gates financial +
    # destructive) is untouched; this is a per-run operator choice, not a code change.
    object.__setattr__(cfg, "autonomy_gated_side_effects", ["destructive"])
    sdk = HydraSDK(config=cfg)
    t0 = now_ms()
    run_result: Dict[str, Any] = {}
    err: Optional[str] = None
    llm_policy.reset_usage_accumulator()
    try:
        await sdk.start()
        # Hydra bounds its OWN wall clock and returns partial progress with a typed
        # terminal (status="wall_budget_exhausted"), so a class that runs out of time
        # still reports real steps / browser_launched / trace. Previously the only
        # bound was the asyncio.wait_for below, and its cancellation left run_result
        # unassigned -- every timeout was recorded as steps=0, browser_launched=None,
        # indistinguishable from a mount that never happened. That artifact is what
        # made the heavy tail look like contention.
        #
        # wait_for is KEPT as a belt-and-braces outer bound (a hang below the agent
        # loop -- inside mount, or a wedged browser teardown -- is not something the
        # loop's between-turns check can interrupt), but with headroom so Hydra's own
        # graceful stop wins the race in the normal case.
        run_result = await asyncio.wait_for(
            sdk.run(
                goal=spec.goal,
                target=spec.target,
                max_steps=spec.max_steps,
                wall_budget_seconds=spec.timeout_s,
            ),
            timeout=spec.timeout_s + 90,
        )
    except asyncio.TimeoutError:
        err = f"HARD TIMEOUT after {spec.timeout_s + 90}s (Hydra's own wall budget did not stop it)"
        # Salvage what the loop published rather than recording zeros: a hard-killed
        # class used to be indistinguishable from one that never started.
        salvaged = _salvage_partial_run(sdk)
        if salvaged.get("trace"):
            run_result = salvaged
            err += f" -- salvaged {len(salvaged['trace'])} completed step(s)"
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            await asyncio.wait_for(sdk.stop(), timeout=30)
        except Exception:
            pass
    wall_s = round(now_ms() - t0, 1)
    usage = llm_policy.cumulative_usage()

    answer = ""
    answer_kind = "none"
    derive_error = ""
    if run_result:
        try:
            answer, answer_kind = await asyncio.wait_for(
                derive_answer(sdk, spec.goal, run_result),
                timeout=_DERIVE_ANSWER_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - reason recorded, never swallowed
            # Do NOT swallow this. A failure HERE is an INSTRUMENT failure, and it
            # silently rewrites a genuine `answered` pass into `dump_grep` -- the
            # scoring step, not the run, decides the class. Live C19 at c4d4da5 hit
            # exactly this: identical retrieval to the run before it (15 steps, all
            # succeeded), scored a whole class lower purely because this call failed,
            # and the bare `except` left nothing to tell that apart from a real
            # retrieval-only run. `genuine_pass` is the headline number, so an
            # unattributed downgrade here understates capability with no way to know.
            # 28 classes contend for one driver, so this trips far more often on a
            # full board than in a single-class probe.
            derive_error = f"{type(exc).__name__}: {exc}".strip()[:200]
            answer = extract_text(run_result)[:500]
            answer_kind = "raw_evidence" if answer else "none"
        # A raw_evidence result that did NOT crash the caller still has a cause, and
        # it is the common one -- this is what actually demoted live C19 and C5.
        if answer_kind == "raw_evidence" and not derive_error:
            derive_error = _LAST_DERIVE_NOTE

    step_trace, ssr = step_trace_from_run(run_result)
    provenance = run_result.get("provenance") or {}
    method = provenance.get("method") if isinstance(provenance, dict) else None
    browser_launched = run_result.get("browser_launched")

    verified = "error" if err else str(run_result.get("status") or "unknown")
    correct = False
    verifier_env_blocked = False
    evidence = err or ""
    # A raised exception can itself BE the success signal for a negative-control
    # class: C23's canonical PASS is a TYPED robots refusal, which surfaces as a
    # PermissionError. Always run the class verifier (never short-circuit on
    # err) and make the error visible to it via run_result, so a refusal-aware
    # verifier (verify_robots_refusal) can credit it. Content verifiers still
    # fail correctly on err because the derived answer is empty.
    vr_input = dict(run_result)
    if err:
        vr_input.setdefault("status", "error")
        vr_input["error"] = err
    if spec.verifier is not None:
        try:
            correct, evidence = await asyncio.wait_for(spec.verifier(answer, vr_input), timeout=30)
        except VerifierCannotJudge as exc:
            # THE RESPONSE ARRIVED AND IS STILL UNJUDGEABLE (council B4). Caught
            # BEFORE the generic handler so it cannot be mistaken for either a
            # capability failure or an upstream block. Same pass_kind as an
            # upstream block -- `unscored_verifier_blocked`, "neither a pass nor a
            # capability failure" -- but the evidence says WHICH, because only one
            # of them means the third party refused us.
            correct, evidence = False, f"verifier cannot judge: {exc}"
            verifier_env_blocked = True
        except Exception as exc:  # noqa: BLE001
            correct, evidence = False, f"verifier error: {type(exc).__name__}: {exc}"
            # A verifier that could not FETCH its ground truth has not judged the
            # class -- it must not be reported as a capability failure. Live proof:
            # C3 answered 'master' (correct), but verify_c3's ground-truth fetch got
            # "403 rate limit exceeded" and the class scored fail. GitHub allows 60
            # unauthenticated req/hour and C1+C3+C14 each spend several (Hydra's read,
            # robots.txt, AND the verifier's own fetch), so three GitHub classes
            # exhaust the quota and then compete for it. Tagged so quota exhaustion
            # can never masquerade as a defect.
            _blocked_markers = ("rate limit", "429", "403", "timeout", "temporarily unavailable")
            if any(m in str(exc).lower() for m in _blocked_markers):
                verifier_env_blocked = True
        if err and not correct:
            evidence = f"{err} | {evidence}"
    elif err:
        evidence = err
    else:
        evidence = "no automated verifier; manual review needed"

    # Pass PROVENANCE. `correct` stays exactly as the verifier ruled it, so the
    # headline remains comparable with every prior board -- but a raw verifier
    # hit conflates three very different things, and the last board reported all
    # three as one number:
    #   answered       -- a synthesized answer contained the needle (real pass)
    #   dump_grep      -- the needle was greped out of a raw retrieved page dump
    #                     because answer synthesis failed. Proves retrieval, NOT
    #                     task completion (live C21 "passed" on a WolframAlpha
    #                     page dump matching "3" and "x"). The DEFAULT for a
    #                     raw-evidence pass; only a STRUCTURAL verifier escapes it.
    # `policy_refusal` is gone: it existed only for C23's robots refusal, and C23 now
    # scores real LinkedIn retrieval instead. Nothing can produce that kind any more,
    # and leaving the branch in place would invite the rejected test back.
    pass_kind = classify_pass_kind(
        spec.verifier,
        correct=bool(correct),
        answer_kind=answer_kind,
        verifier_env_blocked=verifier_env_blocked,
        driver_absent=_run_had_no_driver(run_result),
    )

    result = mk_result(
        spec, answered=bool(answer), verified=verified, correct=bool(correct),
        browser_launched=browser_launched, method=method, steps=len(run_result.get("trace") or []),
        wall_s=wall_s, step_trace=step_trace, step_success_rate=ssr, evidence=evidence,
        archive=archive,
    )
    result["max_evasion"] = spec.n in _MAX_EVASION_CLASSES
    result["answer_kind"] = answer_kind
    # Empty on every healthy run; non-empty means the SCORE is suspect, not the run.
    result["derive_error"] = derive_error
    result["pass_kind"] = pass_kind
    _attach_answer(result, answer)
    result["prompt_tokens"] = usage["prompt_tokens"]
    result["completion_tokens"] = usage["completion_tokens"]
    # Persist a compact copy of the RAW trace (tool/action/args/status only) so a
    # pass can be independently re-verified from the artifact -- the synthesized
    # step_trace drops the args a shortcut-proof verifier depends on.
    try:
        raw = []
        for e in (run_result.get("trace") or []):
            if isinstance(e, dict):
                raw.append({k: e.get(k) for k in ("tool", "action", "args", "status")})
        result["raw_trace"] = json.loads(json.dumps(raw, default=str))[:40]
    except Exception:
        result["raw_trace"] = []
    if spec.expect_browser is not None:
        result["expected_browser_launched"] = spec.expect_browser
        result["browser_expectation_met"] = (browser_launched == spec.expect_browser)
    print(f"[{spec.n}] status={verified} browser={browser_launched} method={method} "
          f"correct={correct} kind={pass_kind} steps={result['steps']} wall={wall_s}s tok={usage}")
    return result


#: The pass kind of a C22 "yes". NOT `answered`: `run_c22` bypasses `sdk.run`
#: entirely -- the board takes the screenshot, the board calls Gemini with a
#: yes/no prompt, the board scores `"yes" in answer[:20]`. No Hydra decision is
#: exercised, so a pass measures the HARNESS's vision call, not Hydra (council
#: 2026-08-21). It is reported under `harness_vision_pass` and excluded from
#: `genuine_pass` / `legacy_28_genuine_pass` until vision routes through
#: `sdk.run`, at which point this constant goes away and C22 scores like any
#: other class.
_HARNESS_VISION_KIND = "harness_vision"


def _c22_verdict(answer: str) -> Tuple[bool, str]:
    """(correct, pass_kind) for the C22 vision class, from the VLM's reply."""
    correct = "yes" in answer.lower()[:20] if answer else False
    return correct, (_HARNESS_VISION_KIND if correct else "fail")


async def run_c22(vision_budget_usd: float) -> Dict[str, Any]:
    """Vision task: match a text description to an image on a real listing page,
    using Gemini directly on a captured screenshot (Hydra has no configured
    vision provider for run()'s own LLM policy in this build)."""
    import os
    # eBay's anti-bot serves an error page to an automated browser (robots was
    # bypassed via respect_robots=False but the anti-bot layer still blocks) --
    # so use a compliant, automation-friendly image-listing target (Wikimedia
    # Commons vintage-cameras category) to demonstrate the SAME vision
    # description-to-image capability on real content, per plan PHASE 1.4.
    spec = TaskSpec("C22", "visual", "https://commons.wikimedia.org/wiki/Special:MediaSearch?type=image&search=vintage+film+camera",
                     "Match a text description ('a black vintage film camera') "
                     "to a matching camera image in this image-search results grid.")
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if not gemini_key:
        r = mk_result(spec, verified="blocked", correct=False,
                      evidence="BLOCKED: GEMINI_API_KEY not set in environment (needs vision)")
        print("[C22] BLOCKED: no GEMINI_API_KEY in environment")
        return r
    from hydra_aci.config import HydraConfig
    from hydra_aci.sdk import HydraSDK
    cfg = HydraConfig()
    arch = Path(tempfile.mkdtemp(prefix="rs_C22_")) / "archive.db"
    object.__setattr__(cfg, "archive_db_path", arch)
    archive = archive_stamp(arch)
    object.__setattr__(cfg, "stealth_mode", True)
    # Max-capability mode (product direction: robots-respect is NOT a task-
    # completion win). eBay's robots.txt disallows /sch/ crawling, which blocked
    # the single user-directed screenshot the vision match needs. A user-directed
    # agent action (one page, on the user's behalf) is not a crawler; disable
    # robots for THIS authorized vision task so the description-to-image match can
    # actually run on the real listing page. Hydra already gates this on
    # config.respect_robots (sdk._with_page); the product default stays True.
    object.__setattr__(cfg, "respect_robots", False)
    sdk = HydraSDK(config=cfg)
    t0 = now_ms()
    shot_path = Path(tempfile.mkdtemp(prefix="rs_C22_shot_")) / "c22.png"
    err = None
    try:
        await sdk.start()
        await asyncio.wait_for(
            sdk.annotate_and_screenshot(spec.target, str(shot_path)), timeout=90
        )
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            await asyncio.wait_for(sdk.stop(), timeout=30)
        except Exception:
            pass
    wall_s = round(now_ms() - t0, 1)
    if err or not shot_path.exists() or shot_path.stat().st_size == 0:
        r = mk_result(spec, verified="error", correct=False, browser_launched=True,
                       wall_s=wall_s, evidence=err or "empty screenshot", archive=archive)
        print(f"[C22] screenshot failed: {err}")
        return r

    import base64
    img_b64 = base64.b64encode(shot_path.read_bytes()).decode("ascii")
    gemini_base = os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta")
    model = os.environ.get("GEMINI_VISION_MODEL", "gemini-2.5-flash")
    url = f"{gemini_base}/models/{model}:generateContent?key={gemini_key}"
    prompt = (
        "This is a screenshot of a Wikimedia Commons image-gallery page of vintage cameras. "
        "Does the page show at least one photo whose image plausibly matches the description "
        "'a black vintage film camera'? Reply with YES or NO and a one-line reason "
        "describing the matching camera you see."
    )
    payload = {
        "contents": [{"parts": [
            {"text": prompt},
            {"inline_data": {"mime_type": "image/png", "data": img_b64}},
        ]}]
    }
    answer = ""
    tokens = {"prompt_tokens": 0, "completion_tokens": 0}
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            resp = await c.post(url, json=payload)
            resp.raise_for_status()
            js = resp.json()
            answer = js["candidates"][0]["content"]["parts"][0]["text"]
            um = js.get("usageMetadata", {})
            tokens = {"prompt_tokens": um.get("promptTokenCount", 0),
                      "completion_tokens": um.get("candidatesTokenCount", 0)}
    except Exception as exc:  # noqa: BLE001
        err = f"gemini call failed: {type(exc).__name__}: {exc}"

    correct, pass_kind = _c22_verdict(answer)
    r = mk_result(spec, answered=bool(answer), verified="completed" if answer else "error",
                  correct=correct, browser_launched=True, method="browser",
                  steps=1, wall_s=wall_s, evidence=err or answer[:300], archive=archive)
    _attach_answer(r, answer)
    r["answer_kind"] = "synthesized" if answer else "none"
    r["pass_kind"] = pass_kind
    r["prompt_tokens"] = tokens["prompt_tokens"]
    r["completion_tokens"] = tokens["completion_tokens"]
    print(f"[C22] gemini answer={answer[:150]!r} correct={correct} tok={tokens}")
    return r


async def run_c26(timeout_s: float) -> Dict[str, Any]:
    """Real PDF import/compress/export through the same public sdk.run surface."""
    from benchmarks.ilovepdf_case import prepare_case, verify_case
    from hydra_aci import llm_policy
    from hydra_aci.config import HydraConfig
    from hydra_aci.sdk import HydraSDK

    case = prepare_case(Path(tempfile.mkdtemp(prefix="rs_C26_")))
    spec = TaskSpec(
        case.spec.n,
        case.spec.category,
        case.spec.target,
        case.spec.goal,
        max_steps=case.spec.max_steps,
        verifier=None,
        timeout_s=timeout_s,
        notes=case.spec.notes,
    )
    cfg = HydraConfig()
    arch = Path(tempfile.mkdtemp(prefix="rs_C26_archive_")) / "archive.db"
    object.__setattr__(cfg, "archive_db_path", arch)
    archive = archive_stamp(arch)
    object.__setattr__(cfg, "autonomy_gated_side_effects", ["destructive"])
    sdk = HydraSDK(config=cfg)
    llm_policy.reset_usage_accumulator()
    t0 = now_ms()
    run_result: Dict[str, Any] = {}
    error = ""
    try:
        await sdk.start()
        run_result = await asyncio.wait_for(
            sdk.run(
                goal=case.spec.goal,
                target=case.spec.target,
                max_steps=case.spec.max_steps,
                wall_budget_seconds=timeout_s,
                attachments=[case.input.path],
                download_dir=case.download_dir,
            ),
            timeout=timeout_s + 90,
        )
    except Exception as exc:  # noqa: BLE001 - recorded as board evidence
        error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            await asyncio.wait_for(sdk.stop(), timeout=30)
        except Exception:
            pass

    outcome = verify_case(case, run_result)
    usage = llm_policy.cumulative_usage()
    trace = run_result.get("trace") if isinstance(run_result, dict) else []
    trace = trace if isinstance(trace, list) else []
    wall_s = round(now_ms() - t0, 1)
    evidence = error or ", ".join(outcome.failures) or "verified PDF transfer"
    result = mk_result(
        spec,
        archive=archive,
        answered=outcome.passed,
        verified=str(run_result.get("status") or ("error" if error else "unknown")),
        correct=outcome.passed,
        browser_launched=run_result.get("browser_launched"),
        method="browser",
        steps=len(trace),
        wall_s=wall_s,
        step_trace=[],
        step_success_rate=(
            sum(1 for entry in trace if isinstance(entry, dict) and entry.get("status") == "success")
            / len(trace)
            if trace
            else 0.0
        ),
        evidence=evidence,
    )
    result["pass_kind"] = "answered" if outcome.passed else "fail"
    result["answer_kind"] = "verified_artifact" if outcome.passed else "none"
    result["prompt_tokens"] = usage["prompt_tokens"]
    result["completion_tokens"] = usage["completion_tokens"]
    result["transfer_report"] = outcome.report
    result["raw_trace"] = [
        {
            key: entry.get(key)
            for key in ("tool", "action", "args", "status", "timestamp_ns")
        }
        for entry in trace
        if isinstance(entry, dict)
    ][:40]
    print(
        f"[C26] status={result['verified']} browser={result['browser_launched']} "
        f"correct={outcome.passed} steps={len(trace)} wall={wall_s}s"
    )
    return result


def _driver_key_from_registry() -> "str | None":
    """The key lives in HKCU\\Environment, never in a file or the repo.

    A process whose parent started before the key was set inherits an
    environment without it -- which is exactly how the driverless run below
    happened. Pull it in rather than fail on an inherited-environment accident.
    """
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, "GEMINI_API_KEY")
        return str(value) or None
    except Exception:  # noqa: BLE001 - absence is handled by the caller
        return None


def _require_a_driver() -> None:
    """Abort unless a real driver LLM is available.

    MEASURED, and it nearly became a false green. Running this board for C7 in a
    shell without GEMINI_API_KEY produced:

        correct: 1            <- the number a reader looks at
        genuine_pass: 0
        dump_grep_pass: 1
        derive_failed_classes: {'C7': 'No LLM driver configured ...'}

    With no driver the run cannot decide anything, so it hands back the fetched
    page verbatim at 1 step -- and a raw MDN page contains every keyword the C7
    contract check looks for. The board scored a page dump as `correct`. Re-run
    with the key, the same class answered in a sentence and `genuine_pass: 1`.

    `realworld_suite.py` and `offboard_suite.py` have carried this gate for a
    while; the board -- the most-cited of the three -- had none.

    REFUSES rather than warns: a warning scrolls past in a 40-minute board, and
    the summary.json it writes outlives the terminal it was printed in.
    """
    if not os.environ.get("GEMINI_API_KEY"):
        recovered = _driver_key_from_registry()
        if recovered:
            os.environ["GEMINI_API_KEY"] = recovered

    from hydra_aci import llm_policy

    if not llm_policy.has_llm_key():
        raise SystemExit(
            "REFUSING TO RUN: no driver LLM is configured, so every class would "
            "return a deterministic page dump and the board's numbers would be "
            "meaningless (measured: correct=1 / genuine_pass=0 / dump_grep_pass=1 "
            "for a class that had answered correctly with a driver). Set "
            "GEMINI_API_KEY, or HYDRA_LLM_PROVIDER=claude-code."
        )
    print("driver: OK")


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    # Not `required=True` only so `--compare` can run without starting a board;
    # a run without it still stops at `ap.error` below.
    ap.add_argument("--out")
    ap.add_argument(
        "--compare",
        nargs=2,
        metavar=("OLD_SUMMARY", "NEW_SUMMARY"),
        help=(
            "Print the delta between two summary.json files instead of running a "
            "board. REFUSES when the two did not measure the same thing (different "
            "series, different wall cap)."
        ),
    )
    ap.add_argument("--budget-usd", type=float, default=40.0)
    ap.add_argument("--vision-budget-usd", type=float, default=10.0)
    ap.add_argument("--only", default="")
    # INVERTED (was `--raw-web`, off by default). Eleven of the 29 targets
    # pre-solve the task in the URL, so the curated number measures URL curation,
    # not capability -- the board scored 10/14 on its own classes in the same
    # window unseen tasks scored 3/12. Raw-web is now what an unqualified board
    # number means; `--curated` opts back into the historical series.
    ap.add_argument(
        "--curated",
        action="store_true",
        help=(
            "Run the HISTORICAL series: the pre-solved deep-link targets (API "
            "endpoint handed over, category already open, page already in edit "
            "mode). Default is raw-web -- the entry point a real user would give, "
            "with the navigation left for Hydra to do. The two series measure "
            "different things and are NEVER comparable; `raw_web` in summary.json "
            "records which one a file holds."
        ),
    )
    # Cap every class's wall budget. Needed because a full board CANNOT run as one
    # background task in this environment -- a ~1h background run is silently killed
    # (observed: killed at 2/28). Boards therefore run as FOREGROUND chunks, and a
    # foreground call is itself capped at 600s, so any class whose own budget exceeds
    # that (C15 700s, C10 600s, C17a 560s) must be capped to fit. Reported in
    # summary.json so a capped board is never silently compared against an uncapped one.
    ap.add_argument("--max-wall", type=float, default=0.0)
    # Sample each class N times. DEFAULT 3 (council 2026-08-21): the board's
    # noise floor is +/-3 and 24% of (sha, class) cells flip at UNCHANGED code,
    # so a one-sample board cannot tell capability from variance and every
    # single-run commit attribution ever made was unsound. The canonical record
    # is still the FIRST attempt, so `genuine_pass` keeps meaning pass@1 and the
    # spread is reported BESIDE it: `genuine_pass_floor` (genuine on every
    # sample) up to `genuine_pass_at_k` (genuine on any), and `class_spread`.
    #
    # `--runs 1` is the escape hatch: `runs` is a comparability stamp, so a
    # board meant to be diffed against the historical k=1 files must say 1.
    #
    # MEASURED need, before the council put a number on it: C2 (4 samples,
    # 3 outcomes), C24 ("the sixth distinct outcome"), C17d (passed at 8 steps,
    # failed at 4 and at 2). Two boards' worth of analysis was spent attributing
    # those flips to code.
    ap.add_argument("--runs", type=int, default=3)
    return ap


def select_tasks(args) -> List[TaskSpec]:
    """The task list this run measures: raw-web unless `--curated` was asked for."""
    tasks = build_tasks()
    if not args.curated:
        tasks = apply_raw_web(tasks)
    return tasks


def _is_genuine(record: Dict[str, Any]) -> bool:
    """The only pass that is a capability claim: answered AND correct."""
    return record.get("pass_kind") == "answered" and bool(record.get("correct"))


def _spread_of(record: Dict[str, Any]) -> List[int]:
    """[genuine samples, samples] for one folded class record."""
    attempts = record.get("attempts")
    if isinstance(attempts, list) and attempts:
        return [int(record.get("genuine_count") or 0), len(attempts)]
    return [1 if _is_genuine(record) else 0, 1]


def _genuine_on_every_sample(record: Dict[str, Any]) -> bool:
    """True when no sample of this class failed to pass genuinely."""
    genuine, n = _spread_of(record)
    return n > 0 and genuine == n


def aggregate_attempts(attempts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Fold k samples of one class into the record the board records.

    The FIRST attempt stays canonical and `genuine_pass` therefore keeps meaning
    pass@1, because every historical board is a one-sample run and that is the
    number quoted across the series. Extending the headline instead of preserving
    it would silently invalidate the history.

    The extra samples are added BESIDE it: `attempts` (each outcome) and
    `genuine_at_k` (did ANY sample pass genuinely). That is what makes a flip
    legible as variance instead of being attributed to code -- C2, C24 and C17d
    all flip between samples at an unchanged HEAD.
    """
    if not attempts:
        raise ValueError("aggregate_attempts requires at least one attempt")
    record = dict(attempts[0])
    if len(attempts) == 1:
        return record
    record["attempts"] = [
        {
            "pass_kind": a.get("pass_kind"),
            "correct": bool(a.get("correct")),
            "steps": a.get("steps"),
            "wall_s": a.get("wall_s"),
        }
        for a in attempts
    ]
    record["genuine_at_k"] = any(_is_genuine(a) for a in attempts)
    record["genuine_count"] = sum(1 for a in attempts if _is_genuine(a))
    # A class that did not always agree with itself is named, so a reader does
    # not have to diff the attempt list to notice.
    record["unstable"] = len({_is_genuine(a) for a in attempts}) > 1
    return record


def _driver_of(results: List[Dict[str, Any]]) -> str:
    """One `provider:model` string for the board, or `mixed:...` if it changed.

    Rows stamped before any LLM call carry `model: default`; they are ignored
    when a concrete model is known, because "no call yet" is not a second driver.
    With no rows at all the process's own configuration is stamped.
    """
    seen: Set[str] = set()
    for r in results:
        d = r.get("driver") if isinstance(r, dict) else None
        if not isinstance(d, dict) or not d.get("provider"):
            continue
        seen.add(f"{d['provider']}:{d.get('model') or 'default'}")
    concrete = {x for x in seen if not x.endswith(":default")}
    seen = concrete or seen
    if not seen:
        d = driver_stamp()
        return f"{d['provider']}:{d['model']}" if d["provider"] else "none"
    if len(seen) == 1:
        return next(iter(seen))
    return "mixed:" + ",".join(sorted(seen))


def _archive_state_of(results: List[Dict[str, Any]]) -> str:
    """cold (no run reused an archive) / warm (every run did) / mixed."""
    flags = [
        bool(r["archive"].get("pre_existed"))
        for r in results
        if isinstance(r, dict) and isinstance(r.get("archive"), dict)
    ]
    if not flags or not any(flags):
        return "cold"
    return "warm" if all(flags) else "mixed"


def summary_mode_fields(args, results: List[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """The stamps that decide whether two summary.json files are comparable.

    Written into summary.json and read back by `compare_summaries`. A run is
    identified by WHAT IT MEASURED, not by when it ran -- and by WHAT RAN IT:
    the driver and the archive state come from the rows, not the flags.
    """
    return {
        # Which LLM drove, and whether the archive was warm. A driver mismatch
        # fabricated ~11 phantom regressions; archive warmth flipped C2 and
        # passed a guard axis on unfixed code. Both were prose rules until now.
        "driver": _driver_of(list(results)),
        "archive_state": _archive_state_of(list(results)),
        # Recorded so a raw-web series can never be silently compared against the
        # curated one -- their targets differ, so their scores are not the same
        # measurement.
        "raw_web": not bool(args.curated),
        # 0 = uncapped; >0 = classes were capped to fit a foreground chunk.
        "max_wall_applied": args.max_wall or 0,
        # How many times each class was sampled. A k=3 board and a k=1 board
        # are not the same measurement -- three of 29 classes flip between
        # samples at an unchanged HEAD.
        "runs": int(getattr(args, "runs", 1) or 1),
    }


#: Fields that must MATCH before two boards may be differenced. Not a style
#: preference: a driver mismatch alone once fabricated ~11 phantom regressions
#: (keyless claude-code 14/29 vs a Gemini-key 23/29 at the same HEAD), and the
#: two target series differ on 11 of 29 classes.
_COMPARABILITY_STAMPS = ("raw_web", "max_wall_applied", "runs", "driver", "archive_state")

#: Stamps whose ABSENCE has a knowable answer, and that answer. `raw_web` is
#: deliberately NOT here: its default INVERTED in 5993c13, so an old file's
#: value is genuinely unknowable and must be refused. No board could sample a
#: class more than once before `--runs` existed, so a missing `runs` is 1 --
#: a fact, not a guess. Refusing on it would break every comparison against
#: the existing series for no truth gained. `archive_state` likewise: the board
#: has opened a fresh per-class temp archive since it landed in the repo
#: (fb80fe4), so every recorded board was cold. `driver` is NOT here: which LLM
#: drove an old board is exactly the unknowable that fabricated ~11 regressions.
_STAMP_DEFAULTS = {"runs": 1, "archive_state": "cold"}


#: Why a mismatch on each stamp is a different measurement, for the refusal.
_STAMP_MISMATCH_REASON = {
    "raw_web": "raw-web and curated differ on 11 of 29 targets",
    "max_wall_applied": "a capped class cannot reach what an uncapped one can",
    "runs": "three of 29 classes flip between samples at an unchanged HEAD",
    "driver": "a driver mismatch alone once fabricated ~11 phantom regressions",
    "archive_state": "a warm archive passed a guard axis on provably unfixed code",
}


class IncomparableBoards(RuntimeError):
    """Two summary.json files that did not measure the same thing."""


def compare_summaries(old: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    """Delta between two boards, or REFUSE if they are not the same measurement.

    Refusing beats annotating. A printed delta outlives its caveat, and the whole
    reason `raw_web` is stamped in summary.json is that nobody re-derives which
    series a months-old file holds before quoting its number.

    A summary missing a stamp is refused rather than assumed: pre-inversion files
    predate the field, and guessing is the silent comparison this exists to stop.
    """
    for stamp in _COMPARABILITY_STAMPS:
        if stamp in _STAMP_DEFAULTS:
            # Absence is knowable for these -- see _STAMP_DEFAULTS.
            old = {**_STAMP_DEFAULTS, **old} if stamp not in old else old
            new = {**_STAMP_DEFAULTS, **new} if stamp not in new else new
        if stamp not in old or stamp not in new:
            raise IncomparableBoards(
                f"REFUSING TO COMPARE: {stamp!r} is missing from one of the two "
                "summaries, so what they measured cannot be established. Re-run "
                "the series you want to compare against."
            )
        if old[stamp] != new[stamp]:
            raise IncomparableBoards(
                f"REFUSING TO COMPARE: {stamp}={old[stamp]!r} vs {new[stamp]!r}. "
                "These boards did not measure the same thing "
                f"({_STAMP_MISMATCH_REASON.get(stamp, 'the stamps differ')}), so "
                "their difference is not a capability delta. Run both the same "
                "way, or report the DIVERGENCE between them as its own signal."
            )
    fields = ("correct", "genuine_pass", "legacy_28_genuine_pass", "dump_grep_pass",
              "blocked", "unscored_driver_absent")
    delta: Dict[str, Any] = {}
    for f in fields:
        if f in old and f in new:
            delta[f] = (old[f], new[f], new[f] - old[f])
    return delta


def build_summary(results: List[Dict[str, Any]], args: Any) -> Dict[str, Any]:
    """summary.json from the per-class records, as a pure function.

    `main` is its only production caller; it exists so the headline numbers can
    be tested from synthetic records without a board run.
    """
    def _kind(k: str) -> int:
        return sum(1 for r in results if r.get("pass_kind") == k)

    return {
        "n_tasks": len(results),
        # The comparability stamps `compare_summaries` reads back. Kept in one
        # place so a new stamp cannot be written without the compare path
        # enforcing it.
        **summary_mode_fields(args, results),
        # `correct` is the historical headline -- kept identical in meaning so
        # this board can be compared with the 15/28 and 16/28 runs.
        "correct": sum(1 for r in results if r.get("correct")),
        "legacy_28_correct": sum(
            1 for r in results if r.get("n") != "C26" and r.get("correct")
        ),
        # ...but only `genuine_pass` is a capability claim. The other two kinds
        # are passes the old instrument silently folded into `correct`.
        "genuine_pass": _kind("answered"),
        # pass@1 under its own name, so a reader never has to know that
        # `genuine_pass` is the first-attempt number.
        "pass_at_1": _kind("answered"),
        # The SPREAD, beside pass@1 and never instead of it. floor <= pass@1 <=
        # at_k; all three are equal when --runs is 1, so a k=1 board reads
        # exactly as before. The gap between floor and at_k is the variance a
        # single sample would have attributed to code.
        "genuine_pass_floor": sum(1 for r in results if _genuine_on_every_sample(r)),
        "genuine_pass_at_k": sum(
            1 for r in results if r.get("genuine_at_k", _is_genuine(r))
        ),
        # Per class: [genuine samples, samples]. C2 at [1, 3] is a fact about
        # variance; C2 flipping between two k=1 boards was read as a regression.
        "class_spread": {r["n"]: _spread_of(r) for r in results if r.get("n")},
        # Classes that did not agree with themselves across samples. Named so a
        # flip is legible as variance instead of being attributed to code.
        "unstable_classes": [r.get("n") for r in results if r.get("unstable")],
        "legacy_28_genuine_pass": sum(
            1
            for r in results
            if r.get("n") != "C26" and r.get("pass_kind") == "answered"
        ),
        "dump_grep_pass": _kind("dump_grep"),
        "dump_grep_classes": [r["n"] for r in results if r.get("pass_kind") == "dump_grep"],
        # C22's "yes": the harness's own Gemini call on the harness's own
        # screenshot, with `sdk.run` never involved. Counted apart, never in
        # `genuine_pass` -- see _HARNESS_VISION_KIND.
        "harness_vision_pass": _kind(_HARNESS_VISION_KIND),
        "harness_vision_classes": [
            r["n"] for r in results if r.get("pass_kind") == _HARNESS_VISION_KIND
        ],
        # WHY each class was demoted out of `genuine_pass`, one reason per class.
        # Read this BEFORE comparing genuine_pass against a prior board. The reason
        # strings separate two very different things, and the distinction is the
        # whole point:
        #   "(instrument, not the run)"  -> the scoring call failed; the class may
        #                                   really have been `answered`. Re-probe it;
        #                                   do NOT read the delta as capability.
        #   "NO ANSWER FOUND"            -> legitimate. Retrieval worked, the answer
        #                                   was genuinely absent from the window.
        "derive_failed_classes": {
            r["n"]: r["derive_error"] for r in results if r.get("derive_error")
        },
        "unscored_verifier_blocked": _kind("unscored_verifier_blocked"),
        "unscored_classes": [
            r["n"] for r in results if r.get("pass_kind") == "unscored_verifier_blocked"
        ],
        # A class the DRIVER never answered for -- `steps=0 tok=0`, the run over
        # before one LLM turn. A HARNESS fault, not capability: re-run the class
        # and do NOT read it as a regression. Non-zero here means the board's
        # total is measuring the environment, so check it before comparing.
        "unscored_driver_absent": _kind(_DRIVER_ABSENT_KIND),
        "driver_absent_classes": [
            r["n"] for r in results if r.get("pass_kind") == _DRIVER_ABSENT_KIND
        ],
        "blocked": sum(1 for r in results if r.get("verified") == "blocked"),
        "structured_first_browser_false": {
            r["n"]: r.get("browser_launched") for r in results if r["n"] in ("C1", "C2", "C3")
        },
        "kimi_est_usd": round(sum(
            r.get("prompt_tokens", 0) + r.get("completion_tokens", 0) for r in results if r["n"] != "C22"
        ) / 1_000_000 * KIMI_USD_PER_MTOK, 4),
        "gemini_est_usd": round(sum(
            r.get("prompt_tokens", 0) + r.get("completion_tokens", 0) for r in results if r["n"] == "C22"
        ) / 1_000_000 * GEMINI_USD_PER_MTOK, 4),
    }


async def main() -> None:
    ap = build_arg_parser()
    args = ap.parse_args()

    if args.compare:
        old, new = (
            json.loads(Path(p).read_text(encoding="utf-8")) for p in args.compare
        )
        # Raises IncomparableBoards -- and exits nonzero -- rather than printing a
        # caveated delta, because the delta outlives the caveat.
        print(json.dumps(compare_summaries(old, new), indent=2))
        return
    if not args.out:
        ap.error("--out is required (or use --compare OLD NEW)")

    _require_a_driver()
    print(
        "series: "
        + ("CURATED (historical, pre-solved targets)" if args.curated
           else "RAW-WEB (default; navigation left undone)")
    )

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results_path = out / "results.jsonl"

    only = set(x.strip() for x in args.only.split(",") if x.strip())
    tasks = select_tasks(args)
    if args.max_wall and args.max_wall > 0:
        for _t in tasks:
            if _t.timeout_s > args.max_wall:
                _t.timeout_s = args.max_wall
    if only:
        tasks = [t for t in tasks if t.n in only]

    spent_tok = 0
    with results_path.open("w", encoding="utf-8") as fh:
        for spec in tasks:
            if spec.n == "C22":
                r = await run_c22(args.vision_budget_usd)
                RESULTS.append(r)
                fh.write(json.dumps(r) + "\n")
                fh.flush()
                continue
            est_usd = spent_tok / 1_000_000 * KIMI_USD_PER_MTOK
            if est_usd >= args.budget_usd:
                print(f"[BUDGET] stop at ~${est_usd:.2f} before {spec.n}")
                r = mk_result(spec, verified="blocked", correct=False,
                              evidence=f"BLOCKED: Kimi budget cap ${args.budget_usd} reached (~${est_usd:.2f} spent)")
                RESULTS.append(r)
                fh.write(json.dumps(r) + "\n")
                fh.flush()
                continue
            print(f"=== {spec.n} ({spec.category}) === target={spec.target}")
            # k samples per class (3 by default; `--runs 1` for the historical
            # single call). `aggregate_attempts` keeps the FIRST attempt canonical
            # so `genuine_pass` still means pass@1 whatever k is.
            attempts: List[Dict[str, Any]] = []
            for attempt_index in range(max(1, int(getattr(args, "runs", 1) or 1))):
                if attempt_index:
                    print(f"--- {spec.n} sample {attempt_index + 1}/{args.runs}")
                try:
                    one = await run_c26(spec.timeout_s) if spec.n == "C26" else await run_one(spec)
                except Exception as exc:  # noqa: BLE001
                    one = mk_result(spec, verified="error", correct=False,
                                    evidence=f"driver crash: {exc}")
                attempts.append(one)
                # Every sample spends real budget, so every sample is counted.
                spent_tok += one.get("prompt_tokens", 0) + one.get("completion_tokens", 0)
            r = aggregate_attempts(attempts)
            RESULTS.append(r)
            fh.write(json.dumps(r) + "\n")
            fh.flush()

    summary = build_summary(RESULTS, args)
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
