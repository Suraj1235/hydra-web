"""The capture may not attach a RANK to a position it cannot verify.

COUNCIL RULING B2. Of `_c2_captured_top_headlines` the chair wrote: "Starved it
is harmless (`[]` today); fed by any attempted route it becomes the most
dangerous function on the board, attaching a specific rank claim to an unverified
position."

THE PREMISE IT RESTED ON IS FALSE, and it was measured false by calling the real
`ActionExecutor._search_text_payload` against news.ycombinator.com with four C2
phrasings::

    "top story title #1 front page"          5 matches   rank1_present=False
    "current #1 story title"                 6 matches   rank1_present=False
    "title of the current number 1 story…"  15 matches   rank1_present=True
    "front page stories"                     1 match     rank1_present=False

The true rank-1 headline was ABSENT ENTIRELY in 3 of 4 phrasings. The capture is
a SPARSE, IDF-SCORED, QUERY-DEPENDENT projection of 1–15 lines out of ~400 — not
a document prefix. Its `matches[].path` values ascend (`line:1, line:7, line:13,
line:27, line:37`), so DOCUMENT order holds, but RANK order does not: position 1
in the capture was the nav bar while rank 1 sat at line:6, unretrieved.

The old docstring asserted the opposite — "HN serves in rank order, so this is a
rank window over the page the run actually read" — which is true of the PAGE and
false of the PROJECTION.

WHAT THE DANGER ACTUALLY WAS. `verify_c2` prints "matched rank #N of the CAPTURED
front page" on that basis. Had the fourth unwrap attempt shipped, four live runs
answering a rank-6 story would each have been recorded as a rank-1 match: FOUR
MANUFACTURED PASSES. The function is safe today only because it happens to
return `[]`.

So the rank claim goes. Grounding — "was this headline on the page the run read"
— is legitimate and stays; ORDINAL grounding is what cannot be honestly derived
here, and the ordinal binder is B3's job with its own abstention.
"""

from __future__ import annotations

import inspect

from benchmarks.realsite_board import _c2_captured_top_headlines, verify_c2


class TestNoRankIsInferredFromPosition:
    def test_the_function_does_not_promise_rank_order(self) -> None:
        # CHECK THE CLAIM, NOT THE SUBSTRING. An earlier version of this test
        # asserted `"rank order" not in doc` and failed against a CORRECT
        # docstring, because the correct docstring must SAY "not in rank order"
        # to warn callers. That is the same substring-for-claim error this board
        # has now produced in four separate verifiers.
        doc = (_c2_captured_top_headlines.__doc__ or "").lower()
        assert "not in rank order" in doc or "never for ordinal" in doc, (
            "the docstring must WARN that the capture is not rank-ordered; a caller "
            "reading it should not be able to believe position implies rank"
        )
        # NO NEGATIVE SUBSTRING CHECK HERE, deliberately. The docstring QUOTES the
        # old false claim ("...ARE the top-ranked stories at read time") so it is
        # not reintroduced, and a substring test cannot tell a quotation from an
        # assertion. Trying it failed against the correct docstring -- the third
        # substring-for-claim error in this one change, and the same defect class
        # this board has now found in four verifiers. The positive requirement
        # above is the one that carries meaning: the warning must be present.

    def test_no_rank_number_is_claimed_in_the_evidence(self) -> None:
        # The evidence string may say the answer was grounded in the captured
        # page. It may NOT name a rank, because position in a sparse projection
        # is not rank.
        src = inspect.getsource(verify_c2)
        assert "matched rank #" not in src, (
            "verify_c2 still prints a rank claim derived from position in the capture"
        )

    def test_grounding_language_survives(self) -> None:
        # Removing the RANK claim must not remove the grounding check itself.
        src = inspect.getsource(verify_c2)
        assert "captured" in src.lower(), "the captured-page grounding path was deleted wholesale"


class TestTheStarvedBehaviourIsUnchanged:
    def test_an_empty_capture_still_yields_nothing(self) -> None:
        assert _c2_captured_top_headlines({"trace": []}) == []

    def test_an_envelope_only_capture_still_yields_nothing(self) -> None:
        run = {"trace": [{"result": str({"success": True, "details": "Clicked"})}]}
        assert _c2_captured_top_headlines(run) == []
