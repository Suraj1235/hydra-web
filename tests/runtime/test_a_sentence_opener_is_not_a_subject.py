"""OB07 spent every one of its 21 steps on source #1 and never tried source #2.

MEASURED trace, driver present, `browser=True`:

     1-21. read_web_page / navigate  -- unicode.org and unicode.org/versions
     answer: "The current Unicode standard defines a total of 159,801
              characters, according to www.unicode.org.
              No source for IANA was read."

The goal names TWO sites and the run never once tried the second. The cause is
upstream of the loop, in subject extraction:

    _goal_subjects  -> ['According', 'Unicode', 'Consortium', 'IANA', 'DNS', 'Tell']
    _MAX_SUBJECT_QUERIES = 3
    searched         -> 'According', 'Unicode', 'Consortium'

**IANA sits at index 3 and never gets a query**, so no IANA destination is ever
discovered and no amount of loop budget could have reached it.

"According" and "Tell" are capitalised because they START SENTENCES, not
because they name anything. The existing guard tries to catch that --

    if match.start() == 0 and index == 0 and stripped is text:

-- but `_SUBJECT_SPLIT_RE` splits on commas, "and", "vs" and "versus", NOT on
sentence boundaries. "According" follows "...have gotten. " in the MIDDLE of
its chunk, so it is never chunk-initial and the guard cannot see it. (The
`stripped is text` identity check narrows it further still, to the single-chunk
case.)

So the signal is the SENTENCE, not the chunk: a capitalised word whose every
occurrence follows a sentence terminator is capitalised by grammar. A word that
also appears mid-sentence somewhere -- "Unicode" in "the current Unicode
standard" -- is a name, and keeps its slot even when it opens a sentence too.
That keeps it a mechanism rather than a list of English opener words to
maintain, which this codebase has paid for before.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime import search_backends as sb
from hydra_aci.runtime.target_resolver import parse_goal

OB07 = (
    "I'm curious how big the internet's core standards have gotten. "
    "According to the Unicode Consortium's own site, roughly how many "
    "characters does the current Unicode standard define? And according "
    "to IANA's own site, roughly how many top-level domains are "
    "currently in the official DNS root zone? Tell me which site gave "
    "you each number."
)

R01 = (
    "What are the latest stable versions of Python, Node.js and Go, "
    "and which of them released most recently?"
)


def test_a_grammar_capital_never_takes_a_slot_from_a_name():
    """THE DEFECT. Both words are capitalised only because a sentence starts,
    and both were searched while IANA was not.

    They are DEMOTED rather than dropped: nothing structural separates
    "According" from a real name used once at a sentence start, so discarding
    them would lose genuine subjects (see the "Go is at version 1.22" case
    below). What must never happen is one of them outranking a real name and
    evicting it under the query cap."""
    subjects = [s.lower() for s in sb._goal_subjects(parse_goal(OB07))]

    for grammar in ("according", "tell"):
        assert subjects.index(grammar) > subjects.index("iana"), subjects
        assert subjects.index(grammar) >= sb._MAX_SUBJECT_QUERIES, subjects


def test_the_second_named_source_survives_the_query_cap():
    """What actually cost OB07 the run: IANA was extracted but sat past the
    cap, so it never got a search and no IANA destination could exist."""
    subjects = [s.lower() for s in sb._goal_subjects(parse_goal(OB07))]

    assert "iana" in subjects, subjects
    assert subjects.index("iana") < sb._MAX_SUBJECT_QUERIES, (
        f"IANA is at index {subjects.index('iana')} of {subjects} and only the "
        f"first {sb._MAX_SUBJECT_QUERIES} are ever searched"
    )


def test_both_named_sites_are_searched():
    """The goal names Unicode and IANA; both must reach the search stage."""
    searched = [
        s.lower() for s in sb._goal_subjects(parse_goal(OB07))[: sb._MAX_SUBJECT_QUERIES]
    ]

    assert "unicode" in searched, searched
    assert "iana" in searched, searched


def test_a_name_that_also_appears_mid_sentence_keeps_its_slot():
    """"Unicode" opens no sentence, but the rule must not depend on that: it
    appears in "the current Unicode standard", which is what makes it a name."""
    assert "unicode" in [s.lower() for s in sb._goal_subjects(parse_goal(OB07))]


def test_a_real_subject_may_still_open_a_sentence():
    """The rule must not throw away a genuine name just because a sentence
    happens to start with it -- only words that NEVER appear mid-sentence are
    grammar capitals."""
    goal = "Go is at version 1.22. Compare that with Python and Node.js, please."

    subjects = [s.lower() for s in sb._goal_subjects(parse_goal(goal))]

    assert "go" in subjects, subjects


@pytest.mark.parametrize(
    "goal",
    [
        R01,
        "Compare the latest release of Django, Flask and FastAPI.",
        "What are the newest versions of Rust, Zig and Go?",
    ],
)
def test_existing_multi_subject_goals_are_unchanged(goal: str) -> None:
    """No regression: these subjects are comma/and-separated inside one chunk
    and follow no sentence terminator, so the new rule must not touch them."""
    subjects = sb._goal_subjects(parse_goal(goal))

    assert len(subjects) > 1, subjects
