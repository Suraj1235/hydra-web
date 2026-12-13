"""Page chrome satisfied "did this run find an answer".

MEASURED live on OB09/OB11, instrumented: each ran ONE `static_data_query`
step, returned page furniture, and reported `stop_reason=verified_success` with
ZERO synthetic refusals. `_run_came_back_empty` is the gate that would have sent
those runs to a better source, and it let both through:

    (a) "Page Last Revised - May 26, 2026 255 characters maximum"
        for "which U.S. state is the third most populous?"   -> False (answered)
    (b) "OECD (2023) - with minor processing by Our World in Data"
        for the Our World in Data life-expectancy goal        -> False (answered)

The gate asks whether a value of the sought KIND occurs anywhere in the text. It
never asks whether that value is the one the goal wanted. So "255 characters
maximum" answers a population question and a citation year answers "what year is
it for". Fixing the count PATTERN (1b3e2d8) did not touch this -- OB11 simply
started passing on a different chrome number, which is how we know the pattern
was not the live defect.

THE RULE HAS TO SURVIVE TWO ANSWERS THAT LOOK LIKE NOTHING, which is why the
obvious version -- "the answer must share words with the goal" -- is wrong:

    (e) "Paris."      for "what is the capital of France"
    (f) "23,190,000." for "how many people live in Shanghai"

Both are CORRECT and neither shares a word with its goal. (e) turns out to be
exempt already, because that goal implies no value kind at all; (f) is the real
constraint.

So: when a goal implies a value kind, the answer must either carry a GOAL-SUBJECT
term, or BE the value. And a goal-subject term is one the SOURCE does not already
supply -- echoing the site you just read is not evidence you answered it. That
last clause is what catches (b): its only overlap with the goal is `our`/`world`/
`data`, and those are in `ourworldindata.org`. It names neither Japan nor life
expectancy.

Being wrong in the strict direction is cheap here and was checked before
choosing this: `_a_fallback_never_returns_a_worse_answer` establishes that the
original answer is preferred over raw served content, so a false "empty" costs
one extra fetch, not the answer.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime.orchestrator import _run_came_back_empty

OB11_GOAL = (
    "According to the U.S. Census Bureau's latest population estimates, "
    "which U.S. state is the third most populous?"
)
OB09_GOAL = (
    "On Our World in Data's interactive chart for life expectancy at birth, "
    "what's the most recent life expectancy figure shown for Japan, and what "
    "year is it for?"
)
OWID_URL = (
    "https://archive.ourworldindata.org/20250903-083611/grapher/"
    "life-expectancy-at-birth-oecd.html"
)


def _read(url):
    return {"results": [{"args": {"url": url}}]}


def test_chrome_carrying_a_number_is_not_an_answer():
    """THE REGRESSION (a) -- this reported verified_success at one step."""
    assert _run_came_back_empty(
        {"answer": "Page Last Revised - May 26, 2026 255 characters maximum "
                   "255 characters maximum reached"},
        OB11_GOAL,
    ) is True


def test_the_source_s_own_citation_line_is_not_an_answer():
    """THE REGRESSION (b) -- its only goal overlap is the site's own name."""
    result = {
        "answer": "OECD (2023) -  with minor processing by Our World in Data",
        **_read(OWID_URL),
    }
    assert _run_came_back_empty(result, OB09_GOAL) is True


def test_echoing_the_source_is_not_evidence_of_an_answer():
    """The clause that does the work in (b), isolated: the SAME text counts as
    an answer when it did not come from that site."""
    text = "OECD (2023) -  with minor processing by Our World in Data"
    assert _run_came_back_empty({"answer": text, **_read(OWID_URL)}, OB09_GOAL) is True
    assert _run_came_back_empty(
        {"answer": text, **_read("https://example.gov/statistics")}, OB09_GOAL
    ) is False


@pytest.mark.parametrize(
    "answer,goal",
    [
        ("Florida is the 3rd most populous U.S. state.", OB11_GOAL),
        ("Japan life expectancy at birth was 84.1 years in 2023.", OB09_GOAL),
    ],
)
def test_a_real_answer_naming_its_subject_is_not_empty(answer, goal):
    """(c) and (d) -- these must not be sent hunting for a better source."""
    assert _run_came_back_empty({"answer": answer, **_read(OWID_URL)}, goal) is False


def test_a_bare_value_is_an_answer_even_though_it_shares_no_word():
    """(f) THE CONSTRAINT that rules out plain goal-token overlap."""
    assert _run_came_back_empty(
        {"answer": "23,190,000."}, "how many people live in Shanghai"
    ) is False


def test_a_bare_value_with_filler_is_still_an_answer():
    """Stripping the value must leave nothing MEANINGFUL, not nothing at all."""
    assert _run_came_back_empty(
        {"answer": "It is 23,190,000."}, "how many people live in Shanghai"
    ) is False


def test_a_goal_with_no_value_kind_is_still_exempt():
    """(e) -- already handled by the kind check, pinned so it stays that way."""
    assert _run_came_back_empty({"answer": "Paris."}, "what is the capital of France") is False


def test_the_r12_answer_still_reads_as_answered():
    """REGRESSION GUARD. R12 was made worse once already by a change in this
    exact function -- its values name their subject, so they must survive."""
    assert _run_came_back_empty(
        {"answer": "Chrome 68.22 % and Safari 16.47 %"},
        "What percentage share do Chrome and Safari have?",
    ) is False


def test_an_absent_answer_is_still_empty():
    """The common path must not move."""
    assert _run_came_back_empty({"answer": ""}, OB11_GOAL) is True
    assert _run_came_back_empty({}, OB11_GOAL) is True
