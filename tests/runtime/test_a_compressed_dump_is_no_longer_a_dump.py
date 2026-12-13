"""The dump compressor never checked whether it had actually compressed.

MEASURED live on OB10 ("the current total U.S. national debt, according to the
U.S. Treasury's own official published figure"), with every stage of the guard
chain instrumented:

    _is_dump_answer(raw)          -> True        17,778 chars
    _compress_dump_to_values(...) -> 12 lines,    3,911 chars
    _finalize_answer(...)         -> accepted it
    _is_dump_answer(FINAL ANSWER) -> True        <-- still a dump

and the suite rejected the run with "answer was a raw page dump". So the guard
was not missing, and it was not bypassed -- it ran, and handed back another
dump. Two mechanical reasons, both general:

1. `_DUMP_VALUE_LINES_MAX` bounds the LINE COUNT at 12 and nothing bounds the
   SIZE. Twelve lines of prose is 3,911 characters against a 900-character
   dump threshold -- 4.3x over. A bound on the wrong dimension is not a bound.

2. Truncation was to the FIRST twelve value-carrying lines in reading order,
   with no notion of which lines the goal was about. On the measured page that
   selected a 522-character image caption ("A financial diagram showing
   fictional budget information with purple icons..."), a fictional worked
   example ("Year 1 | $400 | $500 | -$100"), and 1790s Revolutionary War debt
   -- while the goal asked for today's figure.

3. And `_finalize_answer` accepted ANY output that merely DIFFERED from its
   input (`compressed != text`). It never asked the one question that matters:
   is this still a dump? That is the "success without checking the outcome"
   pattern this codebase keeps producing -- the same shape as an action
   reporting success without looking at the page, and a download verified by
   its filename instead of its bytes.

Fixed by ranking before truncating (relevance decides what survives, the
document's own order decides how it reads) and by bounding against
`_is_dump_answer` ITSELF rather than re-deriving its thresholds -- so the
compressor cannot emit something the caller would still call a dump.

HONEST SCOPE: this does not make OB10 pass. That run also picked a Treasury
explainer page which contains no current-debt figure at all (measured: exactly
one trillion-scale line on it, and it is about the debt-to-GDP ratio), then
declared `verified_success` after one step. Those are separate defects. What
this fixes is that every dump compression now yields a stated-size answer
instead of a shorter dump.
"""
from __future__ import annotations

from hydra_aci.runtime.orchestrator import (
    _STATED_ANSWER_MAX_CHARS,
    _compress_dump_to_values,
    _finalize_answer,
    _is_dump_answer,
)

GOAL = (
    "What is the current total U.S. national debt, according to the "
    "U.S. Treasury's own official published figure?"
)

# Modelled on the measured page: long prose lines that carry a value pattern,
# a fictional example table, and one line that actually answers the goal.
_PROSE = (
    "The U.S. has carried debt since its inception. Debts incurred during the "
    "American Revolutionary War amounted to $75 million, primarily borrowed "
    "from domestic investors and the French Government for war materials. "
    "The Treasury has published this series since 1790 and the figures below "
    "are drawn from that record, which is updated on each business day."
)
_CAPTION = (
    "A financial diagram showing fictional budget information with purple "
    "icons and text. The image has three columns labeled Revenue with a "
    "stacked coin icon, Spending with a receipt icon, and Deficit with a "
    "downward arrow, each illustrating how a shortfall in one year is added "
    "to the total amount owed in the following year of the example shown."
)
# The measured page had 234 lines, 33 of them carrying a sought value kind --
# so the first twelve in reading order were spent long before the answer line.
# Reproduced here: enough long value-carrying filler to exhaust a 12-line
# budget, with the line that answers the goal sitting after it.
_FILLER = [
    f"{_PROSE} Section {n} of the historical record covers the period from "
    f"17{n:02d} onward and restates those figures for comparison."
    for n in range(1, 8)
] + [
    f"{_CAPTION} This illustration was published in 20{n:02d}."
    for n in range(10, 16)
]
PAGE = "\n".join(
    [
        "Small U.S. flag  An official website of the United States government",
        *_FILLER,
        "Year 1 | $400 | $500 | -$100 |",
        "Year 2 | $600 | $800 | -$200 |",
        "The current total national debt is $38,102,441,882,304.11 as of 2026-08-07.",
        "In accordance with the 2014 DATA Act, federal agencies submit data quarterly.",
        "Comparing a country's debt to its gross domestic product reveals capacity.",
    ]
)


def test_the_measured_shape_no_longer_survives_as_a_dump():
    """THE REGRESSION -- the compressor's own output was still a dump."""
    out = _compress_dump_to_values(PAGE, GOAL)
    assert out, "nothing was compressed at all"
    assert not _is_dump_answer(out), f"still a dump: {len(out)} chars"


def test_the_output_is_bounded_by_size_not_only_by_line_count():
    """Twelve lines of prose was 3,911 chars against a 900-char threshold."""
    out = _compress_dump_to_values(PAGE, GOAL)
    assert len(out) <= _STATED_ANSWER_MAX_CHARS, len(out)


def test_the_goal_relevant_line_beats_the_irrelevant_ones():
    """Reading order picked an image caption and a fictional example table over
    the line that answers the question."""
    out = _compress_dump_to_values(PAGE, GOAL)
    assert "38,102,441,882,304" in out, out


def test_every_emitted_line_is_verbatim_from_the_source():
    """No model call, so no fabrication surface -- that property must hold."""
    out = _compress_dump_to_values(PAGE, GOAL)
    source = set(ln.strip() for ln in PAGE.splitlines())
    for line in out.splitlines():
        stem = line.split("   [figures in ")[0]
        assert stem in source, stem


def test_the_output_stays_in_the_document_s_own_order():
    """Ranking decides what survives; it must not scramble what is read."""
    page = "\n".join(
        [
            "Chrome holds a 68.22 % share of the browser market this quarter.",
            "Safari holds a 16.47 % share of the browser market this quarter.",
        ]
    )
    out = _compress_dump_to_values(page, "what market share do Chrome and Safari have")
    assert out
    assert out.index("Chrome") < out.index("Safari"), out


def test_a_two_value_goal_still_keeps_both_values():
    """R12's documented case: one retained line gave Chrome and dropped Safari."""
    page = "\n".join(
        [
            "Chrome holds a 68.22 % share of the browser market this quarter.",
            "Safari holds a 16.47 % share of the browser market this quarter.",
            "Firefox holds a 2.61 % share of the browser market this quarter.",
        ]
    )
    out = _compress_dump_to_values(page, "what market share do Chrome and Safari have")
    assert "68.22" in out and "16.47" in out, out


def test_finalize_refuses_a_compression_that_is_still_a_dump():
    """The outcome check. `compressed != text` was the whole test before, so a
    shorter dump counted as a success."""
    still_a_dump = "x " * 2000
    assert _is_dump_answer(still_a_dump)
    assert _finalize_answer(still_a_dump, "how much does it cost") is None


def test_a_stated_answer_is_left_alone():
    """The common path must not move: a real answer is not a dump."""
    assert _finalize_answer("The debt is $38.1 trillion as of 2026-08-07.", GOAL) is None


def test_a_goal_with_no_typed_value_is_untouched():
    assert _compress_dump_to_values(PAGE, "explain the history of this agency") is None


def test_nothing_to_compress_is_not_an_error():
    assert _compress_dump_to_values("", GOAL) is None
    assert _finalize_answer("", GOAL) is None


def test_a_page_with_no_value_lines_returns_nothing():
    prose = "\n".join(["This page discusses fiscal policy in general terms."] * 4)
    assert _compress_dump_to_values(prose, GOAL) is None
