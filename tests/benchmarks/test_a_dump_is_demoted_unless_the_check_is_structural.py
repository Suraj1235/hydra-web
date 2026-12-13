"""Dump demotion FAILED OPEN: 14 verifiers were unmarked, so a raw page dump
containing "master" or a price scored `answered`.

The board scores a pass `dump_grep` -- "proves retrieval, NOT task completion" --
when the answer is a raw retrieved page (`answer_kind == "raw_evidence"`) and the
verifier's needle was found inside it. But the demotion only fired when the
verifier carried `is_contains_verifier`. Fourteen did not (C1, C3, C9, C16, C10,
C11, C15, C17a-d, C18, C23, C24), so on those classes a dump that happened to hold
the right word was a genuine pass. A 403 envelope once scored one (council
2026-08-21: "dump demotion FAILS OPEN on 14 verifiers").

INVERTED: a raw_evidence pass is `dump_grep` by DEFAULT. Only a verifier marked
STRUCTURAL -- a trace / artifact / ground-truth check that a page dump cannot
satisfy (C15 typed wikitext in the trace, C17a five real form mutations, C17c a
persisted settings change, C24 the order-complete page reached through three or
more traced actuations) -- keeps a
raw-evidence pass as `answered`, because for those the "answer" text was never
what was judged.
"""
from __future__ import annotations

import pytest

import benchmarks.realsite_board as board
from benchmarks.realsite_board import classify_pass_kind


async def _unmarked(answer, run):  # a verifier nobody annotated
    return True, "ok"


async def _structural(answer, run):
    return True, "ok"


_structural.is_structural_verifier = True  # type: ignore[attr-defined]


def _kind(verifier, **over):
    facts = dict(correct=True, answer_kind="raw_evidence",
                 verifier_env_blocked=False, driver_absent=False)
    facts.update(over)
    return classify_pass_kind(verifier, **facts)


def test_a_dump_that_satisfies_an_unmarked_verifier_is_dump_grep_not_answered() -> None:
    assert _kind(_unmarked) == "dump_grep"


def test_a_dump_that_satisfies_a_structural_verifier_stays_answered() -> None:
    assert _kind(_structural) == "answered"


def test_a_synthesized_answer_is_answered_on_either_kind_of_verifier() -> None:
    assert _kind(_unmarked, answer_kind="synthesized") == "answered"
    assert _kind(_structural, answer_kind="synthesized") == "answered"


def test_the_contains_marker_still_demotes() -> None:
    """The old opt-in marker is now redundant with the default, never weaker."""
    v = board.make_contains_verifier(["1991"])
    assert _kind(v) == "dump_grep"


def test_the_other_verdicts_are_untouched() -> None:
    assert _kind(_unmarked, correct=False) == "fail"
    assert _kind(_unmarked, correct=False, driver_absent=True) == board._DRIVER_ABSENT_KIND
    assert _kind(_unmarked, verifier_env_blocked=True) == "unscored_verifier_blocked"
    # a structural verifier that judged False is a plain fail, not a pass of any kind
    assert _kind(_structural, correct=False) == "fail"


def test_a_missing_verifier_cannot_make_a_pass_answered() -> None:
    assert _kind(None) == "dump_grep"


# ---------------------------------------------------------------------------
# which board verifiers are structural -- the marked set, by name
# ---------------------------------------------------------------------------

STRUCTURAL = ("verify_c15", "verify_c17a", "verify_c17c", "verify_c24_checkout_complete")

#: The fourteen the council named, minus the four that are genuinely structural,
#: plus the three that already carried the contains marker. A dump that
#: satisfies any of these proves retrieval only.
NOT_STRUCTURAL = (
    "verify_c1", "verify_c3", "verify_c9", "verify_c16", "verify_c10", "verify_c11",
    "verify_c17b", "verify_c17d", "verify_c18", "verify_c23_linkedin_jobs",
    "verify_c2", "verify_c7", "verify_c12",
)


@pytest.mark.parametrize("name", STRUCTURAL)
def test_the_structural_verifiers_are_marked(name: str) -> None:
    assert getattr(getattr(board, name), "is_structural_verifier", False) is True


@pytest.mark.parametrize("name", NOT_STRUCTURAL)
def test_a_content_verifier_is_not_marked_structural(name: str) -> None:
    assert getattr(getattr(board, name), "is_structural_verifier", False) is False


def test_every_board_task_verifier_demotes_a_dump_unless_marked() -> None:
    """Across the real task table: a raw-evidence pass is `answered` ONLY on a
    verifier that is marked structural. No unmarked verifier can slip through."""
    for spec in board.build_tasks():
        if spec.verifier is None:
            continue
        kind = _kind(spec.verifier)
        marked = getattr(spec.verifier, "is_structural_verifier", False)
        assert kind == ("answered" if marked else "dump_grep"), (spec.n, kind, marked)
