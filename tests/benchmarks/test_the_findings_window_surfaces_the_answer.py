"""A long payload must surface the answer into the window, not head-slice it away.

MEASURED live at 49c8920: C19, C20 and C21 all failed with

    inner-llm reported the answer absent on both attempts (up to a 24KB window)

while C20's own verifier, reading the SAME run, reported "states the count and
names albert einstein". The answer was in the retrieved content; the synthesizer
never saw it.

`build_findings_window` head-slices: a single payload becomes `live[0][:budget]`.
Anything past character 24,000 is invisible, however relevant. The board's own
code already names the cost of this exact failure::

    A failure HERE is an INSTRUMENT failure, and it silently rewrites a genuine
    `answered` pass into `dump_grep`.

So the board UNDERSTATES capability when a page is long — and the 24KB budget was
itself added because live C19 hit this once already ("required=['upc','poetry']
found=['upc','poetry'], yet answer_kind=raw_evidence"). Raising the budget again
would just move the cliff; a head slice is the wrong shape.

RULED OUT FIRST, by A/B, so this is not a guess: B1 (the capture excluding
Hydra's own prose) and B5 (ordered-list numbering) were each disabled and
re-measured. C19/C20/C21 failed IDENTICALLY in every leg. Neither change causes
this.

THE FIX REUSES AN EXISTING IDEA, not a new one: `_static_data_query` already
scores lines against the query when a page exceeds its render window, precisely
to "surface the answer line INTO the window". The window builder should select
relevant lines from an over-budget payload rather than taking its head.

The equal-share behaviour across multiple payloads is UNCHANGED -- it exists so a
two-source goal (C6 needs python.org's version AND Wikipedia's 1991) carries both
facts, and C9's single-source window is unaffected when it fits.
"""

from __future__ import annotations

from benchmarks.realsite_board import build_findings_window

FILLER = "irrelevant boilerplate line about navigation and cookies\n"
NEEDLE = "The Nobel Prize in Physics 1921 was awarded to Albert Einstein, count 42.\n"


def _long_payload_with_answer_at_the_tail(budget: int) -> str:
    """A payload whose answer sits well past *budget* -- the measured shape."""
    head = FILLER * ((budget // len(FILLER)) + 200)
    return head + NEEDLE


class TestTheAnswerSurvivesABudget:
    def test_a_tail_answer_reaches_the_window(self) -> None:
        payload = _long_payload_with_answer_at_the_tail(12000)
        window = build_findings_window([payload], budget=12000, question="who won and what is the count")
        assert "Albert Einstein" in window, (
            "the answer sat past the budget and was head-sliced away -- exactly the "
            "measured C19/C20/C21 failure"
        )

    def test_it_still_respects_the_budget(self) -> None:
        payload = _long_payload_with_answer_at_the_tail(12000)
        window = build_findings_window([payload], budget=12000, question="who won and what is the count")
        assert len(window) <= 12000 * 1.1, f"window blew its budget: {len(window)}"


class TestExistingBehaviourIsUnchanged:
    """These are why the fix must not be a rewrite."""

    def test_a_payload_that_fits_is_returned_whole(self) -> None:
        payload = "short and complete answer: 42"
        assert build_findings_window([payload], budget=12000, question="what") == payload

    def test_two_sources_still_both_appear(self) -> None:
        # C6 needs python.org's version AND Wikipedia's 1991; a head-slice of one
        # source would drop the other entirely.
        a = "python.org says the latest version is 3.14.7\n" * 200
        b = "wikipedia says python was first released in 1991\n" * 200
        window = build_findings_window([a, b], budget=6000, question="version and release year")
        assert "3.14.7" in window and "1991" in window

    def test_no_payloads_is_empty(self) -> None:
        assert build_findings_window([], budget=12000, question="anything") == ""

    def test_it_works_without_a_question(self) -> None:
        # The question is an optional hint; callers that omit it must still get a
        # bounded window rather than an error.
        payload = "some content here"
        assert build_findings_window([payload], budget=12000) == payload
