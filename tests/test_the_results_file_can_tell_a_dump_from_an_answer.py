"""The results file cannot tell whether an answer was a page dump.

MEASURED while sizing a change to `_guard_run_answer`: every recorded off-board
answer is classified "not a dump" by `_is_dump_answer`, and not because the
runs were clean.

    _STATED_ANSWER_MAX_CHARS = 900          # a dump is longer than this
    offboard_suite.run_one stores  ans[:900]

The stored value is truncated to EXACTLY the threshold, so `len(answer) > 900`
is false for every row that has ever been written. A 40,000-char page dump and
a one-line answer are recorded identically as far as that check is concerned.

The cost is not cosmetic. Replaying 272 recorded rows to ask "which answers
would a dump-blanking change affect?" returned 0 of 0 -- an answer that looks
like proof of safety and is really proof of blindness. That is the same failure
as a verifier grading a token instead of a claim: the instrument reports on
something other than what is being asked.

Storing the true length costs one integer per row and makes the property
recoverable without inflating the file with full page dumps -- which is why the
truncation exists and should stay.
"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "live"))

from hydra_aci.runtime.orchestrator import _STATED_ANSWER_MAX_CHARS  # noqa: E402


def _row_for(answer: str) -> dict:
    """The row shape `offboard_suite.run_one` writes, built by the same rules."""
    import offboard_suite

    return offboard_suite.build_result_row(
        sid="OBxx_test",
        ok=False,
        result={"status": "completed", "stop_reason": "verified_success", "trace": []},
        answer=answer,
        wall_s=1.0,
        expect="anything",
    )


def test_a_truncated_answer_still_records_its_true_length():
    """THE DEFECT: the stored text is capped at exactly the dump threshold, so
    length alone can never reveal a dump after the fact."""
    dump = "Root Zone Management. " * 400

    row = _row_for(dump)

    assert len(str(row["answer"])) <= 900, "the file must not swell with page dumps"
    assert row["answer_chars"] == len(dump)
    assert row["answer_chars"] > _STATED_ANSWER_MAX_CHARS


def test_a_short_answer_records_its_own_length():
    row = _row_for("Florida.")

    assert row["answer_chars"] == len("Florida.")
    assert row["answer_chars"] <= _STATED_ANSWER_MAX_CHARS


def test_an_empty_answer_is_zero_not_missing():
    """A run that produced nothing must be distinguishable from one whose length
    was never recorded."""
    assert _row_for("")["answer_chars"] == 0


def test_the_truncation_boundary_is_not_ambiguous():
    """At exactly the threshold the stored text is indistinguishable from a
    truncation, which is the whole reason the length is stored separately."""
    exact = "x" * _STATED_ANSWER_MAX_CHARS
    longer = "x" * (_STATED_ANSWER_MAX_CHARS * 3)

    assert _row_for(exact)["answer_chars"] == _STATED_ANSWER_MAX_CHARS
    assert _row_for(longer)["answer_chars"] == _STATED_ANSWER_MAX_CHARS * 3
    assert len(str(_row_for(exact)["answer"])) == len(str(_row_for(longer)["answer"]))
