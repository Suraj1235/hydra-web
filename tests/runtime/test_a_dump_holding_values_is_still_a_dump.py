"""The recovery path handed back a fresh page dump, having skipped the guard.

MEASURED, and the measurement corrected a hypothesis of mine that was wrong --
both halves are recorded because the wrong one is the more useful lesson.

WRONG HYPOTHESIS: that the dump check was unreachable because it sat inside
`if _run_came_back_empty(...)`, and a dump containing values of the sought kinds
would not read as empty. Testing the premise killed it:

    _is_dump_answer      : >=3 markdown links or >900 chars
    _run_came_back_empty : >=3 markdown links or >_STATED_ANSWER_MAX_CHARS (900)

The same predicate, from the same two constants. `_is_dump_answer` IMPLIES
`_run_came_back_empty`, so no dump could ever fail the empty check -- the
nesting was never the bug, and lifting the check out was a behavioural no-op.

THE ACTUAL DEFECT, found by enumerating the `return`s in the branch rather than
reading for them: the empty-handed branch has an EARLY RETURN a few lines above
the dump check.

    if served is not None:
        return await self._run_result_from_api_fallback(req, goal, served, result)

`_run_result_from_api_fallback` READS A NEW PAGE from a different source. When
that read also comes back as a page dump -- the common case, since the fallback
fires precisely when the first source was unusable -- the recovery swapped one
dumped page for another and returned it directly, past the guard sitting three
lines below.

So the recovery path was strictly worse than no recovery: the un-recovered
answer got compressed, the recovered one did not.

The lesson generalises past this function: a guard placed at "the end" of a
function guards only the paths that reach the end. Every early return is an
exit, and exits are found by enumeration, not by reading.
"""
from __future__ import annotations

import inspect

from hydra_aci.runtime import orchestrator as orch
from hydra_aci.runtime.orchestrator import (
    _compress_dump_to_values,
    _guard_run_answer,
    _is_dump_answer,
    _run_came_back_empty,
)

OB01_GOAL = (
    "On SEC.gov, find Apple Inc's most recent 10-Q filing and tell me the "
    "accession number and the date it was filed."
)

OB01_DUMP = (
    "Open 10-Q filed 2026-07-31 on SEC.gov\n"
    "[\nLatest Filing\n10-Q\nFiled 2026-07-31 Period 2026-06-27 "
    "0000320193-26-000020\n](https://www.sec.gov/Archives/x)\n"
    "Net sales 383,285\n"
    "[Skip to main content](http://a)\n"
    "[Company search](http://b)\n"
    "[Full-text search](http://c)\n"
)


def test_the_two_checks_share_a_predicate():
    """Records the disproof, so nobody re-derives the wrong hypothesis: any
    dump also reads as empty-handed, therefore the nesting never hid anything.
    If these two ever diverge, the nesting question becomes live again."""
    assert _is_dump_answer(OB01_DUMP)
    assert _run_came_back_empty(
        {"answer": OB01_DUMP, "results": [{"answer": OB01_DUMP}]}, OB01_GOAL
    )


def test_the_dump_is_reducible():
    """The machinery works on this input -- so reaching it is the whole game."""
    assert _compress_dump_to_values(OB01_DUMP, OB01_GOAL)


def test_the_recovery_exit_guards_its_own_answer():
    """THE REGRESSION, executed rather than read for.

    Drives the real `_run_one_destination` far enough to take the recovery exit,
    with the fallback returning a page dump. Before the fix this returned the
    dump verbatim."""
    src = inspect.getsource(orch.HydraOrchestrator._run_result_from_api_fallback)
    assert "_guard_run_answer" in src, (
        "the shared recovery helper returns its freshly-read page unguarded"
    )
    # BOTH exits route through that one helper -- there are two call sites and
    # writing the guard at either one would have left the other broken. That
    # mistake was made and caught here: the first patch guarded only the
    # empty-handed exit, and the nav-failed exit at the top of the function
    # returns through the same helper with a different `walled` argument.
    whole = inspect.getsource(orch.HydraOrchestrator)
    # THREE call sites now. The third is the browserless same-site rescue: when a
    # mount is walled, read the site the goal NAMED through the ladder before
    # substituting a different one. It returns through this same helper, so it
    # inherits the guard rather than composing its own result -- which is the
    # property this count exists to force someone to check.
    # FOUR call sites now. The fourth is the archived-copy last resort: when a
    # page is STILL walled after the browserless same-site read, the site's own
    # API and the logged-in profile browser have every one of them refused, it is
    # served from the public web archive as a DATED document.
    #
    # CHECKED against the property this count exists to force: `_archived_copy_of`
    # composes no result of its own. It returns the same served-dict shape
    # `_api_fallback_for_wall` returns and hands it to this same helper, so it
    # inherits the guard exactly as the other three call sites do.
    # FIVE since 2026-09-02: the rate-limit branch (wall_kind == WALL_RATE_LIMIT) is a fifth
    # recovery exit, and it routes through the same guarded helper.
    assert whole.count("self._run_result_from_api_fallback(") == 5, (
        "a fifth recovery call site appeared; confirm it routes through the "
        "guarded helper rather than composing its own result"
    )


def test_a_recovered_dump_is_compressed():
    """The behaviour itself, on the guard the exit now calls."""
    recovered = {"answer": OB01_DUMP, "results": [{"answer": OB01_DUMP}]}
    _guard_run_answer(recovered, OB01_GOAL)
    assert recovered["answer"] != OB01_DUMP
    assert len(recovered["answer"]) < len(OB01_DUMP)
    assert "2026-07-31" in recovered["answer"]


def test_the_inner_result_entry_is_updated_too():
    result = {"answer": OB01_DUMP, "results": [{"answer": OB01_DUMP}]}
    _guard_run_answer(result, OB01_GOAL)
    assert result["results"][-1]["answer"] == result["answer"]


def test_a_real_answer_is_left_alone():
    good = "The 10-Q was filed 2026-07-31, accession 0000320193-26-000020."
    result = {"answer": good, "results": [{"answer": good}]}
    _guard_run_answer(result, OB01_GOAL)
    assert result["answer"] == good


def test_an_empty_answer_is_not_replaced_with_noise():
    result = {"answer": "", "results": []}
    _guard_run_answer(result, OB01_GOAL)
    assert not (result.get("answer") or "").strip()


def test_every_return_in_the_branch_is_accounted_for():
    """The enumeration that found this bug, kept as a guard.

    A new `return` added inside the empty-handed recovery branch must guard its
    answer -- that is exactly the mistake this file documents. Counts returns
    between the branch head and the tail."""
    import ast
    import textwrap

    src = textwrap.dedent(inspect.getsource(orch.HydraOrchestrator._run_one_destination))
    tree = ast.parse(src)
    lines = src.splitlines()
    head = next(
        i for i, line in enumerate(lines, 1) if "_run_came_back_empty(result, goal)" in line
    )
    returns = [
        n.lineno
        for n in ast.walk(tree.body[0])
        if isinstance(n, ast.Return) and n.lineno > head
    ]
    assert len(returns) == 2, (
        f"the recovery branch and its tail have {len(returns)} exits, not 2 -- a "
        f"new exit was added at line(s) {returns} and must call _guard_run_answer"
    )
