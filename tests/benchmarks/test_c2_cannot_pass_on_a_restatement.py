"""C2 must not pass on a goal restatement, a one-token title, or a dump.

COUNCIL RULING B0 (run wf_26c99223-d10, chairman): "Everything else repairs a
safety catch on a gun already firing." Confirmed independently before writing
this, by running `verify_c2`'s own `_matches` logic:

    _matches("Hacker News front page redesign",
             "The #1 story on the Hacker News front page")        -> True
    tokens("Mojo 1.0")                                            -> ['mojo']
    _matches("Mojo 1.0", "{'success': True, 'details': 'mojo...'}") -> True
    _matches("Show HN: I built a database", "Show HN: I built a rocket") -> True

Three independent holes:

1. **60% word overlap over a ONE-TOKEN title is a single substring test.**
   `[w for w in re.findall(r'[a-z0-9]+', t.lower()) if len(w) > 3]` drops "1.0",
   so "Mojo 1.0" reduces to {mojo} and any text containing "mojo" scores 1.0.

2. **The `norm(title)[:20]` prefix arm cross-matches templated titles.** Two
   different "Show HN: I built a ..." posts share their first 20 characters.

3. **`verify_c2` grades the ANSWER, not `run_result`** -- and carries no
   `is_contains_verifier` marker, so `realsite_board.py` scores it
   `pass_kind='answered'` even when `answer_kind == 'raw_evidence'`. The board's
   own taxonomy says only an answer-substring verifier can be satisfied by a raw
   dump; `verify_c2` is one and was not declared one.

ON-DISK PROOF this already happened: `scratchpad/board_dece2b9_cc/A_C1_C2_C3/
results.jsonl` rec 2 -- `correct=True, pass_kind='answered',
answer_kind='raw_evidence'`, answer beginning `{'success': True, 'details':
'Static app data query completed...`. A historical C2 pass is not trustworthy.

The fix REUSES the board's existing dump_grep classification rather than adding a
parallel one: declare the verifier for what it is, and tighten its matcher.
"""

from __future__ import annotations

import pytest

from benchmarks.realsite_board import verify_c2, _c2_title_matches_answer

GOAL = "The #1 story on the Hacker News front page"


class TestARestatementIsNotAnAnswer:
    def test_a_goal_restatement_does_not_match(self) -> None:
        assert not _c2_title_matches_answer("Hacker News front page redesign", GOAL)

    def test_a_one_token_title_is_not_matched_by_overlap_alone(self) -> None:
        # "Mojo 1.0" -> {mojo}; a page dump mentioning mojo must not satisfy it.
        assert not _c2_title_matches_answer(
            "Mojo 1.0", "{'success': True, 'details': 'the mojo language page'}"
        )

    def test_two_templated_titles_do_not_cross_match(self) -> None:
        assert not _c2_title_matches_answer(
            "Show HN: I built a database", "Show HN: I built a rocket"
        )


class TestARealAnswerStillMatches:
    """Over-reach controls. Tightening must not stop C2 ever passing."""

    def test_the_exact_title_matches(self) -> None:
        assert _c2_title_matches_answer(
            "Gemini 3.7 Flash", "The top story is Gemini 3.7 Flash, posted 2 hours ago."
        )

    def test_a_title_stated_with_surrounding_prose_matches(self) -> None:
        assert _c2_title_matches_answer(
            "Understanding is the new bottleneck",
            "The #1 item right now is 'Understanding is the new bottleneck' with 312 points.",
        )

    def test_a_one_token_title_still_matches_when_actually_stated(self) -> None:
        # The one-token rule must not make a genuinely-answered short title
        # unpassable -- it must require the title verbatim instead.
        assert _c2_title_matches_answer("Mojo 1.0", "The current top story is Mojo 1.0.")


class TestTheVerifierDeclaresWhatItIs:
    def test_it_is_marked_as_an_answer_substring_verifier(self) -> None:
        # The board branches on this to score a raw dump as `dump_grep` rather
        # than `answered`. verify_c2 reads the ANSWER, so it qualifies.
        assert getattr(verify_c2, "is_contains_verifier", False) is True


@pytest.mark.asyncio
class TestTheDumpDoesNotPass:
    async def test_a_tool_envelope_answer_does_not_satisfy_c2(self) -> None:
        answer = "{'success': True, 'details': 'Static app data query completed'}"
        ok, _evidence = await verify_c2(answer, {"trace": [{"result": answer}]})
        assert ok is False
