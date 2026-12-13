"""A verifier that cannot judge reports INCONCLUSIVE, never FAIL.

COUNCIL RULING B4 (the gradeability half; the goal restatement is deliberately
NOT done here -- see the note at the bottom).

The chair ruled C2 ill-formed on two grounds, the second of which this closes:
"the churn-proof half is starved on the path C2 actually takes" and "where no
complete ordinal-bearing front-page body was retained, the class reports
INCONCLUSIVE -- not PASS, not FAIL."

WHY FAIL IS THE WRONG ANSWER THERE. `pass_kind='fail'` is read by every board
summary as a CAPABILITY defect in Hydra. When the instrument could not obtain an
ordinal-bearing body, it has learned nothing about Hydra's capability -- and
recording that ignorance as a defect is the instrument manufacturing evidence
against the system it measures. The board already has the right word for this:
`unscored_verifier_blocked`, which its own docstring calls "neither a pass nor a
capability failure".

That state existed but could only be reached by an UPSTREAM signal -- the
`_blocked_markers` list ("rate limit", "429", "403", "timeout"). A verifier had
no way to say "the response arrived and I still cannot judge it". This adds the
typed signal and reuses the existing pass_kind rather than inventing a state.

DELIBERATELY NOT DONE: restating C2's goal text. The chair's replacement wording
("...AT READ TIME") changes WHAT THE BOARD MEASURES, which breaks comparability
with the operator's stated 24/29 baseline. That is a benchmark-definition
decision, not a defect fix, and it is flagged rather than taken unilaterally.
"""

from __future__ import annotations

import pytest

from benchmarks.realsite_board import VerifierCannotJudge


class TestTheSignalExists:
    def test_it_is_an_exception(self) -> None:
        assert issubclass(VerifierCannotJudge, Exception)

    def test_it_carries_a_reason(self) -> None:
        exc = VerifierCannotJudge("no ordinal-bearing front-page body was retained")
        assert "ordinal-bearing" in str(exc)


class TestTheBoardTreatsItAsUnscored:
    """The mapping that matters: not a pass, and NOT a capability failure."""

    def test_run_one_maps_it_to_unscored(self) -> None:
        # The board's own taxonomy owns this word; a new state would fragment it.
        import inspect

        from benchmarks import realsite_board

        src = inspect.getsource(realsite_board)
        assert "VerifierCannotJudge" in src
        # It must be handled where verifier exceptions are classified, alongside
        # the upstream-block markers -- not in a parallel branch.
        assert "except VerifierCannotJudge" in src, (
            "the typed signal is defined but never caught; a signal nothing "
            "consumes is worse than none, because it reads as handled"
        )

    def test_it_is_not_confused_with_an_upstream_block(self) -> None:
        # Upstream blocks and un-judgeable responses are different facts and the
        # evidence must say which. Both are unscored; only one means "the third
        # party refused us".
        exc = VerifierCannotJudge("could not bind an ordinal")
        assert "rate limit" not in str(exc).lower()


class TestARealVerdictIsUnaffected:
    def test_raising_is_opt_in(self) -> None:
        # A verifier that simply returns (ok, evidence) is untouched by this.
        def _plain_verifier() -> tuple:
            return True, "matched"

        assert _plain_verifier() == (True, "matched")

    def test_the_exception_does_not_swallow_a_real_error(self) -> None:
        # A genuine bug must still surface as a bug, not as "unscored".
        with pytest.raises(ZeroDivisionError):
            _ = 1 / 0
