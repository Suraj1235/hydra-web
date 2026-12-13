"""A goal that opens with an interrogative word is a question, "?" or not.

`goal_seeks_a_value` gates final-answer synthesis outright: when it is False the
orchestrator logs "goal is not value-seeking" and returns None, so the run
composes no answer at all. It decides on `"?" in goal or any marker in
_VALUE_SEEKING_MARKERS`, and the marker list is a hand-maintained table of
phrasings: "how many", "what is", "which ", "when did", "tell me" ...

MEASURED -- the table has a hole exactly where the commonest web question sits:

    what is the capital of Peru      True
    which company owns Instagram     True
    when did Debian 1.1 ship         True
    who founded SpaceX               False   <-- no answer composed

`who` is missing, and so are `where`, `whose` and `whom`. A user asking "who is
the CEO of Anthropic" gets a run that retrieves correctly and then declines to
state an answer.

FIXED AS A RULE, NOT A TABLE ENTRY. Adding "who " to the list would close this
hole and leave the next one open -- the standing instruction here is to fix the
class rather than the case. A goal whose FIRST word is an interrogative is a
question whether or not it carries a question mark; that single rule covers
who/what/which/when/where/why/whose/whom/how together, and it is a property of
English rather than a list someone must remember to extend.

The marker table stays: it catches mid-sentence phrasings ("On the Debian site,
tell me the codename") that no opening-word rule can see. The two are
complementary, and the rule removes the pressure to keep growing the table.

Bounded on purpose -- FIRST word only. "I want to know who runs it" opens with
"I", and a goal mentioning "what" in passing ("check what happens when you
click submit") is an instruction, not a question. Those still fall through to
the marker table, which is exactly where they belong.
"""
from __future__ import annotations

import pytest

from hydra_aci.text_scoring import goal_seeks_a_value


@pytest.mark.parametrize(
    "goal",
    [
        "who founded SpaceX",
        "who is the current CEO of Anthropic",
        "where is the head office of Bosch",
        "whose signature is on the filing",
        "whom does the policy apply to",
        "why did the release slip",
    ],
)
def test_an_interrogative_opening_counts_without_a_question_mark(goal):
    assert goal_seeks_a_value(goal), (
        f"{goal!r} composes no answer at all -- synthesis is gated off"
    )


@pytest.mark.parametrize(
    "goal",
    [
        "what is the capital of Peru",
        "which company owns Instagram",
        "when did Debian 1.1 ship",
        "how many states are there",
    ],
)
def test_the_cases_the_table_already_covered_still_pass(goal):
    """Guard against a rewrite that closes the hole and opens another."""
    assert goal_seeks_a_value(goal)


@pytest.mark.parametrize(
    "goal",
    [
        "On the Debian project's official website, tell me the codename",
        "find the total net sales for that year",
        "summarize the release history",
    ],
)
def test_mid_sentence_markers_still_work(goal):
    """The table catches what an opening-word rule cannot see."""
    assert goal_seeks_a_value(goal)


@pytest.mark.parametrize(
    "goal",
    [
        "click the checkout button",
        "upload the file and submit the form",
        "log in with the stored credentials",
    ],
)
def test_an_instruction_is_still_not_a_question(goal):
    """The gate must stay meaningful -- if everything is value-seeking, the
    check is dead code and every action run pays for a synthesis call."""
    assert not goal_seeks_a_value(goal)


def test_an_interrogative_in_passing_is_not_an_opening():
    """FIRST word only, deliberately. This is an instruction that happens to
    contain 'what'."""
    assert not goal_seeks_a_value("check what happens when you click submit")


def test_leading_whitespace_and_case_do_not_matter():
    assert goal_seeks_a_value("  Who founded SpaceX")
    assert goal_seeks_a_value("WHO FOUNDED SPACEX")


def test_a_word_merely_starting_with_an_interrogative_does_not_count():
    """`whole`, `whether`, `however` all begin with interrogative letters. A
    prefix match would sweep them in."""
    assert not goal_seeks_a_value("whole milk inventory for the depot")
    assert not goal_seeks_a_value("whether to proceed is up to the operator")
