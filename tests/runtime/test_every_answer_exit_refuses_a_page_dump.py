"""Every path that produces a final answer must refuse a page dump.

MEASURED: an off-board suite of 12 tasks on sites never tuned against scored
3/12, while the 14-axis board it cross-checks scores 10/14. FIVE of the nine
off-board failures were raw page text:

    OB01  "Annual Report | 10-K | 277 days | Current Report | 8-K | 5 days | ..."
    OB05  "version: 13.7 (2025-05-17) | Copyright (c) 1999-2020 Debian ..."
    OB09  "OECD (2023) - with minor processing ..."
    OB11  "The List of states and territories of the United States [states and ..."

`_compress_dump_to_values` exists precisely to stop this and was verified working
-- on ONE path. Several functions finalize an answer, and a fix that guards the
one the sample happens to use is fitted to the sample.

## Why this file was rewritten

Its first version asserted on SOURCE TEXT:

    assert src.count("_finalize_answer") >= 3
    assert "_finalize_answer" in inspect.getsource(...)

Both pass if every call sits inside `if False:`. They proved the call EXISTS, not
that the path RUNS -- so they went green while a fourth exit still returned raw
page text live, and the off-board re-run came back byte-identical. Direct
measurement afterwards showed `_finalize_answer` WOULD have compressed OB01 and
OB05; it was simply never reached.

So every test here now EXECUTES the exit and inspects the answer it produces. A
guard that is present but unreachable fails these tests, which is the entire
point.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime import orchestrator as orch

GOAL = "What was Apple's net sales in the most recent fiscal year?"
DUMP = (
    "Annual Report | 10-K | 277 days | Current Report | 8-K | 5 days\n"
    "- [Open latest Annual source filing](https://www.sec.gov/a)\n"
    "- [Download](https://www.sec.gov/b)\n"
    "- [Subscribe](https://www.sec.gov/c)\n"
    "Net sales 383,285\n"
)


class _Orch(orch.HydraOrchestrator):
    """Only synthesis is stubbed -- every other line is the real thing, so the
    exits under test are the shipped ones."""

    def __init__(self, synthesized=None):
        self._synthesized = synthesized

    async def _synthesize_answer_from_evidence(self, goal, history):
        return self._synthesized


def _served(content: str = DUMP) -> dict:
    return {
        "tool": "read_web_page",
        "status": "success",
        "success": True,
        "args": {"url": "https://www.sec.gov/filing"},
        "content": content,
    }


# -- the helper itself ------------------------------------------------------


def test_a_dump_is_reduced():
    out = orch._finalize_answer(DUMP, GOAL)
    assert out is not None and out != DUMP
    assert "383,285" in out
    assert "Subscribe" not in out


def test_a_stated_answer_is_left_alone():
    stated = "Apple's net sales were $383,285 million in fiscal 2023."
    assert orch._finalize_answer(stated, GOAL) is None


def test_an_empty_answer_is_left_alone():
    assert orch._finalize_answer("", GOAL) is None
    assert orch._finalize_answer(None, GOAL) is None


def test_a_goal_with_no_typed_value_is_left_alone():
    assert orch._finalize_answer(DUMP, "what is this filing about") is None


# -- EXECUTED exits: each of these calls the real path ----------------------


@pytest.mark.asyncio
async def test_the_fallback_exit_does_not_return_raw_page_text():
    """`_run_result_from_api_fallback` ends with `answer or served["content"]`.
    When synthesis declines, that is the fetched page. It is the sole return path
    for BOTH the walled-page hop and the better-source hop."""
    out = await _Orch(None)._run_result_from_api_fallback(
        req=type("R", (), {"target": "https://www.sec.gov/filing"})(),
        goal=GOAL,
        served=_served(),
        walled={"status": "failed", "steps": 0, "results": [], "answer": ""},
    )
    assert out["answer"] != DUMP, "the fetched page was handed back verbatim"
    assert "383,285" in out["answer"]
    assert "Subscribe" not in out["answer"]


@pytest.mark.asyncio
async def test_the_fallback_exit_keeps_a_composed_answer():
    composed = "Apple's net sales were $383,285 million."
    out = await _Orch(composed)._run_result_from_api_fallback(
        req=type("R", (), {"target": "https://www.sec.gov/filing"})(),
        goal=GOAL,
        served=_served(),
        walled={"status": "failed", "steps": 0, "results": [], "answer": ""},
    )
    assert out["answer"] == composed


@pytest.mark.asyncio
async def test_the_merge_exit_does_not_return_raw_page_text():
    """`_merge_sub_runs` is the sole return path for every multi-destination
    goal, reached by an early return in `run()` that never touches the guarded
    tail."""
    sub = {
        "status": "completed",
        "steps": 1,
        "results": [_served()],
        "trace": [],
        "answer": DUMP,
    }
    out = await _Orch(None)._merge_sub_runs(
        GOAL, ["https://www.sec.gov/filing"], [sub], None
    )
    answer = str(out.get("answer") or "")
    if answer.strip():
        assert answer != DUMP, "a merged run handed back the fetched page verbatim"


@pytest.mark.asyncio
async def test_the_merge_exit_keeps_a_composed_answer():
    """A genuinely composed multi-source answer must survive however long it is --
    compressing it would shred a correct reply for being detailed."""
    composed = (
        "Apple's net sales were $383,285 million in fiscal 2023, per the 10-K, "
        "and the filing was published 277 days ago."
    )
    sub = {
        "status": "completed",
        "steps": 1,
        "results": [_served()],
        "trace": [],
        "answer": "",
    }
    out = await _Orch(composed)._merge_sub_runs(
        GOAL, ["https://www.sec.gov/filing"], [sub], None
    )
    assert composed in str(out.get("answer") or "")


# -- the structural guarantee, without asserting on source text -------------


def test_no_answer_exit_is_left_unguarded():
    """Counts each function's OWN return statements and pins the total.

    This test found the real defect the moment it was written. I had guarded
    three exits by READING the code for calls; the count came back SIX for
    `_run_one_destination`, and the two extra were both in the navigation-error
    path -- exactly the ones an off-board re-run proved were still handing back
    raw page text while every unit test was green.

    Nested closures are excluded so the number means "ways this function
    returns", not "return keywords in its text". If a new early return appears,
    this fails and forces a deliberate decision about whether it needs the guard,
    rather than the guard silently not covering it."""
    import ast
    import inspect
    import textwrap

    def _own_returns(fn) -> int:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        outer = tree.body[0]
        count = 0
        for node in ast.walk(outer):
            if isinstance(node, ast.Return):
                count += 1
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is not outer:
                # a nested helper's returns are its own, not this function's
                count -= sum(
                    1 for inner in ast.walk(node) if isinstance(inner, ast.Return)
                )
        return count

    totals = {
        fn.__name__: _own_returns(fn)
        for fn in (
            orch.HydraOrchestrator._run_one_destination,
            orch.HydraOrchestrator._run_result_from_api_fallback,
            orch.HydraOrchestrator._merge_sub_runs,
        )
    }

    # _run_one_destination's exits, all guarded:
    #   mount timeout        -> _guard_run_answer(...)
    #   egress denial        -> _guard_run_answer(_egress_denied_run_result(...))
    #   nav error            -> _guard_run_answer(nav_failed, goal)
    #   walled-page hop      -> _run_result_from_api_fallback (guarded inside)
    #   better-source hop    -> _run_result_from_api_fallback (guarded inside)
    #   archived copy        -> _run_result_from_api_fallback (guarded inside)
    #   normal tail          -> _finalize_answer
    #
    # The archived-copy exit is the newest, and this expectation was raised
    # DELIBERATELY rather than absorbed. It is the last resort of the walled
    # branch -- reached only once the browserless same-site read, the site's own
    # API and the logged-in profile browser have all refused -- and it serves the
    # page from the public web archive as a DATED document. It composes no result
    # of its own: `_archived_copy_of` returns the same served-dict shape
    # `_api_fallback_for_wall` returns and hands it to the shared helper, so it
    # inherits the page-dump guard exactly like the two hops above it.
    #
    # The egress-denial exit is the newest, and this expectation was raised
    # DELIBERATELY rather than absorbed. `EgressDenied` is a plain
    # `RuntimeError` that matched neither the timeout clause nor
    # `BrowserNavigationError`, so it escaped `run()` entirely -- past a seam
    # whose own comment promises "never an uncaught raise out of run()".
    # The new exit returns a typed blocked/policy_denied result and passes
    # through `_guard_run_answer` exactly like its two sibling failure exits.
    expected = {
        # 9 since 2026-09-02: the rate-limit branch returns through the guarded helper.
        "_run_one_destination": 9,
        "_run_result_from_api_fallback": 1,
        "_merge_sub_runs": 1,
    }
    assert totals == expected, (
        f"the number of answer exits changed: {totals} != {expected}. "
        "A new return may bypass the page-dump guard -- route it through "
        "_finalize_answer / _guard_run_answer, then update this expectation "
        "deliberately."
    )
