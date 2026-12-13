"""Hydra's OWN truncation banner was served to the caller as the answer.

MEASURED at HEAD, off-board suite, cold with `HYDRA_ARCHIVE_DB` pinned --
OB11_ordinal_third_state, 26 steps, answer 897 characters:

    '[TRUNCATED: this is 19695 of 27031 characters -- this document. The text
      below is NOT the whole document: do NOT state a total or a count from it,
      and do NOT conclude that something is absent merely because it is not
      below. Re-read this URL with a narrower `query` to bring the part you need
      into view.]
     Intercensal esti...'

That banner is not page content and not a finding. It is HYDRA'S OWN INSTRUCTION
TO ITS DRIVER -- "do NOT state a total or a count from it" -- and it was handed
back as the answer to the goal.

WHY THE DUMP GUARD MISSED IT: 897 characters, and `_is_dump_answer` fires at
**more than 900**, or on three markdown links. Three characters under the bar.

NO RELEVANCE JUDGEMENT IS NEEDED HERE, which is what makes this safe to fix.
Deciding whether an answer carries the value a goal *sought* is item 24, and the
council deferred relevance; two extractor rewrites in this project were measured
WORSE, so a heuristic there is forbidden. This is different in kind: the banner is
a literal HYDRA GENERATES, it is only ever prefixed to page content, so an answer
containing one IS a page dump by construction. It is a fact about the text, not a
judgement about its meaning.

ALL THREE PRODUCERS are matched, because a marker that catches one is a marker
that misses the other two:

    action_executor.py:627   '[TRUNCATED: this is {shown} of {total} characters -- ...'
    orchestrator.py:9001     '... TRUNCATED: the first {n} of {m} characters of the page ...'
    sdk.py:4561              '[TRUNCATED: this is the first {n} of {m} characters of the page.'

SEAM: `_is_dump_answer` is the existing owner of "this answer is really page
text". Detecting it there means the run then goes through
`_compress_dump_to_values` first -- so a truncated page carrying real values is
COMPRESSED to them rather than blanked, which is strictly better than either
serving the banner or discarding the page.
"""

from __future__ import annotations

from hydra_aci.runtime.orchestrator import _is_dump_answer

#: Verbatim from the failing OB11 run (897 chars in full; head kept here).
OB11_ANSWER = (
    "[TRUNCATED: this is 19695 of 27031 characters -- this document. The text "
    "below is NOT the whole document: do NOT state a total or a count from it, "
    "and do NOT conclude that something is absent merely because it is not "
    "below. Re-read this URL with a narrower `query` to bring the part you need "
    "into view.]\nIntercensal estimates of the resident population."
)

ORCHESTRATOR_BANNER = (
    "[This action navigated the browser to https://example.gov/x. TRUNCATED: "
    "the first 2000 of 41233 characters of the page follow -- this is NOT the "
    "whole page, so do not state a total from it:]\nSome page text."
)

SDK_BANNER = (
    "Population by state.\n\n[TRUNCATED: this is the first 6000 of 51002 "
    "characters of the page. A field you cannot find may simply lie past this "
    "cut.]"
)


def test_the_measured_banner_answer_is_a_dump() -> None:
    """THE MEASURED CASE: 897 chars, three under the threshold, banner and all."""
    assert _is_dump_answer(OB11_ANSWER) is True, (
        "Hydra's own truncation banner was accepted as a stated answer"
    )


def test_the_orchestrator_banner_is_caught_too() -> None:
    """A marker that catches one producer misses the other two."""
    assert _is_dump_answer(ORCHESTRATOR_BANNER) is True


def test_the_sdk_banner_is_caught_too() -> None:
    assert _is_dump_answer(SDK_BANNER) is True


def test_prose_that_merely_mentions_truncation_is_not_a_dump() -> None:
    """THE BOUND. The word is not the banner: an answer may legitimately talk
    about truncation, and demoting it would trade one wrongness for another."""
    answer = (
        "The export was truncated by the vendor before delivery, so the report "
        "covers only the first quarter. TRUNCATED records are re-sent nightly."
    )

    assert _is_dump_answer(answer) is False


def test_a_short_stated_answer_is_still_not_a_dump() -> None:
    """THE CONTROL: the ordinary path must not move."""
    assert _is_dump_answer("Apple's FY2023 net sales were $383.3 billion.") is False


def test_an_empty_answer_is_not_a_dump() -> None:
    """Absence is its own outcome and is owned elsewhere."""
    assert _is_dump_answer("") is False
    assert _is_dump_answer(None) is False
