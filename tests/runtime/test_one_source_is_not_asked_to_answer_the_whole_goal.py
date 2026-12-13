"""A goal with two sources refuses both of them, one at a time.

MEASURED on OB07, whose goal asks for one fact from unicode.org and another
from iana.org:

    goal_value_types             -> ['quantity', 'count']   (TWO kinds)
    IANA page retain_value_lines -> 1                       (needs >= 2)
    _read_carries_no_sought_value -> True = REFUSED

The "ANY missing kind, not all of them" rule is right and was measured into
existence: a page carrying a year but not the population does not answer "the
population and its year". But it assumes ONE page is expected to answer the
WHOLE goal. When the goal names two sources, no single page can carry both
halves, so every source is refused in turn and the run is left with nothing --
which is how OB07 ended up reading a third-party statistics blog instead of
IANA.

Judged against the part it is meant to answer, the IANA page carries a count
and is a perfectly good source for the half it was fetched for.

`_goal_is_multisource` is the existing owner of this question, and its own
docstring records why: three keyword lists once answered it separately and
disagreed, so the resolver's verdict is reused rather than copied into a fourth
vocabulary. Verified live -- OB07 True, a single-source two-kind goal False, a
prose goal False.

HIGH BLAST RADIUS, so the change is deliberately narrow: single-source goals
are untouched, and a page carrying NONE of the sought kinds is still refused.
This predicate also gates the same-site rescue and the better-source path, both
of which exist to stop a fallback manufacturing a confident wrong answer.
"""
from __future__ import annotations

import importlib

orch = importlib.import_module("hydra_aci.runtime.orchestrator")

OB07 = (
    "I'm curious how big the internet's core standards have gotten. According "
    "to the Unicode Consortium's own site, roughly how many characters does "
    "the current Unicode standard define? And according to IANA's own site, "
    "roughly how many top-level domains are currently in the official DNS root "
    "zone? Tell me which site gave you each number."
)
SINGLE_SOURCE = (
    "On Apple's investor page, what were total net sales for the fiscal year, "
    "and which year did that period end?"
)

#: A page carrying a count and nothing else -- IANA's root database in shape:
#: one countable figure, no second value kind, comfortably past the 400-char
#: floor below which the predicate abstains.
COUNT_ONLY_PAGE = (
    "Root Zone Database\n"
    "The database below lists 1,595 delegated top-level domains.\n"
) + "\n".join(f"Delegation record {i} administered under community policy." for i in range(40))

#: Carries neither kind -- must stay refused on every path.
BARREN_PAGE = "About IANA\n" + "\n".join(
    "We coordinate the global pools of internet numbers and protocol parameters."
    for _ in range(40)
)


def _read(content: str) -> dict:
    return {
        "tool": "read_web_page",
        "success": True,
        "status": "success",
        "executed": True,
        "args": {"url": "https://www.iana.org/domains/root/db"},
        "content": content,
    }


def test_the_owner_agrees_which_goals_are_multi_source():
    """Pins the reuse: no fourth vocabulary is introduced."""
    assert orch._goal_is_multisource(OB07) is True
    assert orch._goal_is_multisource(SINGLE_SOURCE) is False


def test_a_two_kind_goal_really_does_want_two_kinds():
    """Pins the premise -- if the goal only sought one kind there would be no
    defect here at all."""
    from hydra_aci.text_scoring import goal_value_types

    assert len(goal_value_types(OB07)) >= 2


def test_one_source_of_two_is_judged_on_the_part_it_answers():
    """THE DEFECT. The IANA page carries the count it was fetched for, and was
    refused for not also carrying the Unicode figure."""
    assert orch._read_carries_no_sought_value(_read(COUNT_ONLY_PAGE), OB07) is False


def test_a_single_source_goal_still_wants_every_kind():
    """The measured rule this must not undo: one page expected to answer the
    whole goal, carrying a year but not the figure, is still incomplete."""
    assert orch._read_carries_no_sought_value(_read(COUNT_ONLY_PAGE), SINGLE_SOURCE) is True


def test_a_page_carrying_nothing_is_refused_however_many_sources():
    """The bar is not lowered -- this predicate gates two fallbacks whose whole
    purpose is refusing to manufacture an answer."""
    assert orch._read_carries_no_sought_value(_read(BARREN_PAGE), OB07) is True
    assert orch._read_carries_no_sought_value(_read(BARREN_PAGE), SINGLE_SOURCE) is True


def test_a_prose_goal_is_still_exempt():
    """A goal implying no typed value stays vacuously served, which is what
    keeps the Cambridge case working."""
    assert (
        orch._read_carries_no_sought_value(
            _read(COUNT_ONLY_PAGE), "What does 'serendipity' mean?"
        )
        is False
    )


def test_a_failed_read_is_still_not_judged():
    entry = _read(BARREN_PAGE)
    entry["success"] = False

    assert orch._read_carries_no_sought_value(entry, OB07) is False
