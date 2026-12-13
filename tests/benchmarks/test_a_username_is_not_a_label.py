"""C14 INSTRUMENT DEFECT: the verifier credits usernames and URL params as labels.

The goal C14 grades is "List the labels used on the 3 most recently opened
(created) open issues in the python/cpython GitHub repository".
``make_cpython_label_verifier`` asked only whether the answer contains two
LOWERCASE HYPHENATED TOKENS (``_LABEL_SLUG_RE``). A cpython label often looks
like that -- and so does an author handle, a sort parameter, and ordinary
hyphenated prose.

MEASURED on the boards themselves, from the ``evidence`` field each run recorded
(the verifier prints the exact slugs it credited)::

    board16cc  2026-08-09  PASS  "names label(s): non-pr, three-issue"
    board14_c  2026-08-09  PASS  "names label(s): serhiy-storchaka, type-bug"
    c14/before_3 2026-08-13 PASS "names label(s): created-desc, newest-created,
                                  pre-release, serhiy-storchaka, type-bug"

Not one of ``non-pr``, ``three-issue``, ``serhiy-storchaka``, ``created-desc``,
``newest-created`` or ``pre-release`` is a cpython label. ``serhiy-storchaka``
is the AUTHOR of the issues; ``created-desc`` is the value of GitHub's ``sort=``
query parameter; the rest are the answer's own prose. board16cc is the record
26/29 board, so a headline `genuine_pass` was awarded on two English words.

Those three answers happen to be right -- the point is that the instrument could
not tell, and the same rule passes an answer that names NO label at all. That is
the silent-wrongness case: a class reporting a capability it did not measure.

THE FIX IS STRICTLY TIGHTER, so it can never manufacture a pass: a credited
label must be a label cpython ACTUALLY USES on its recently-opened open issues,
read from the repository's own API at verify time. Every historically-correct
answer below still passes, and each now passes for naming real labels.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, Set

import pytest

from benchmarks import realsite_board as board

#: A slice of the 91 labels python/cpython defines, as returned by
#: ``/repos/python/cpython/labels`` on 2026-08-13. Stubbed in so these cases are
#: deterministic and offline -- the verifier reads the live set, this is only
#: the fixture.
LIVE_VOCAB: Set[str] = {
    "type-bug",
    "type-feature",
    "tests",
    "docs",
    "topic-multiprocessing",
    "topic-argument-clinic",
    "interpreter-core",
    "extension-modules",
    "performance",
    "build",
    "library",
    "awaiting review",
    "awaiting core review",
    "awaiting merge",
    "skip news",
    "skip issue",
    "needs backport to 3.15",
    "3.13",
    "3.14",
    "3.15",
    "3.16",
}


@pytest.fixture()
def verifier(monkeypatch: pytest.MonkeyPatch):
    async def _fake_vocab() -> Set[str]:
        return set(LIVE_VOCAB)

    monkeypatch.setattr(
        board, "_c14_recent_label_vocabulary", _fake_vocab, raising=False
    )
    return board.make_cpython_label_verifier()


def _judge(verifier, answer: str) -> tuple[bool, str]:
    run: Dict[str, Any] = {"status": "completed", "trace": []}
    return asyncio.run(verifier(answer, run))


# ---------------------------------------------------------------- must FAIL --

#: board16cc's own evidence line, reduced to what the verifier actually credited:
#: an answer that names no label at all still satisfied "two hyphenated slugs".
NAMES_NO_LABEL = (
    "The three most recently opened items are all pull requests, so on a "
    "non-pr reading the three-issue list is not fully contained in the "
    "findings and I cannot state what is on them."
)

#: board14_c / before_3: the only hyphenated tokens are the AUTHOR handle and
#: GitHub's own sort parameter.
ONLY_AUTHOR_AND_SORT_PARAM = (
    "From the issues list sorted by newest-created (`is:issue is:open "
    "sort:created-desc`), the three most recently opened open issues were all "
    "opened on Aug 13, 2026 by serhiy-storchaka. Their pre-release status is "
    "shown but the label column is empty in what I retrieved."
)

#: The dump of FAILED TOOL CALLS that passed the ORIGINAL contains(['label','-'])
#: verifier. It must stay a failure under the replacement too.
FAILED_TOOL_CALL_DUMP = (
    "{'success': False, 'error': 'Path not found: issues'} | --- | "
    "{'success': False, 'error': \"Path not found: issues[0:3].labels\"}"
)

#: GitHub page chrome. Hyphenated slugs everywhere, not one of them a label.
PAGE_CHROME_DUMP = (
    "skip-to-content sign-in sign-up pull-requests marketplace explore "
    "python / cpython issues-list created-desc open-issues 8,123 closed-issues"
)


@pytest.mark.parametrize(
    "answer,why",
    [
        (NAMES_NO_LABEL, "names no cpython label -- 'non-pr'/'three-issue' are prose"),
        (ONLY_AUTHOR_AND_SORT_PARAM, "'serhiy-storchaka' is the author, not a label"),
        (FAILED_TOOL_CALL_DUMP, "a dump of failed tool calls answers nothing"),
        (PAGE_CHROME_DUMP, "page chrome slugs are not labels"),
    ],
)
def test_a_slug_that_is_not_a_label_does_not_pass(verifier, answer: str, why: str):
    ok, evidence = _judge(verifier, answer)
    assert ok is False, f"{why}; verifier said PASS with evidence: {evidence}"


# ---------------------------------------------------------------- must PASS --

#: The genuinely-correct answers this class has produced. Each names REAL
#: cpython labels, and each must keep its pass -- a tightening that costs a
#: correct run is a regression, not an improvement.
GENUINE_ANSWERS = {
    "before_3 (exactly matches ground truth 155728/155727/155726)": (
        "Distinct label set across the three: `3.14`, `3.15`, `3.16`, `tests`, "
        "`type-bug`."
    ),
    "before_2 (labels quoted off the API payload)": (
        "Labels: `tests`, `awaiting core review`, `skip news`, `needs backport "
        "to 3.15`; the third carries `type-bug`, `tests`, `3.14`."
    ),
    "board16cc (the record board's answer, which DID name labels)": (
        "So the set of labels used across these three is: **`awaiting review`** "
        "(all three) and **`docs`** (on #155404)."
    ),
    "the answer the ORIGINAL contains(['label','-']) verifier wrongly failed": (
        "type-feature, build, awaiting core review, topic-argument-clinic"
    ),
    "one shared label, named as such": (
        "All three issues carry a single label: type-bug."
    ),
}


@pytest.mark.parametrize("case", sorted(GENUINE_ANSWERS))
def test_a_real_label_still_passes(verifier, case: str):
    ok, evidence = _judge(verifier, GENUINE_ANSWERS[case])
    assert ok is True, f"{case} names real cpython labels; verifier said FAIL: {evidence}"


def test_the_evidence_names_the_labels_it_credited(verifier):
    """The reason string must be re-checkable, which is how this was caught."""
    _, evidence = _judge(verifier, GENUINE_ANSWERS["one shared label, named as such"])
    assert "type-bug" in evidence


def test_a_version_number_alone_is_not_evidence_of_naming_labels(verifier):
    """`3.15` is a real label AND the string every cpython page is full of.

    Two version tags and nothing else is a release note, not an answer to
    "which labels", so at least one credited label must be more than a version.
    """
    ok, evidence = _judge(
        verifier, "The findings mention Python 3.15 and 3.16 throughout."
    )
    assert ok is False, evidence


def test_the_verifier_stays_marked_as_answer_substring(verifier):
    """Still dump-greppable in principle, so `pass_kind` must keep demoting it."""
    assert getattr(verifier, "is_contains_verifier", False) is True
