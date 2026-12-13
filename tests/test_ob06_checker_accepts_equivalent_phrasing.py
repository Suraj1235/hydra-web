"""OB06 graded the word "same", not the idea it stands for.

MEASURED. OB-A dropped 3/12 -> 2/12 and OB06 flipped PASS -> FAIL on two
consecutive re-runs. The answer was not wrong:

    "a request method is considered 'idempotent' if the request can be repeated
     without causing additional side effects beyond what would be caused by the
     initial request"

That is RFC 9110's idempotence, correctly stated. `_states_idempotent_definition`
is a keyword conjunction requiring, among other things, the literal token
"same" -- and this phrasing expresses sameness as "no ADDITIONAL effect beyond
the initial request". Same claim, different vocabulary, graded as a failure.

So the earlier "regression" was mostly a wording lottery: the baseline pass
happened to use the word "same" and a later run did not. That is the C7 defect
again in a different file -- a proximity/keyword proxy standing in for a claim --
and it matters more than one class, because a checker that drifts run to run
cannot tell you whether the agent improved.

Fixed by accepting the equivalent formulation explicitly: an answer may express
sameness either as "the same effect" or as "no further/additional effect beyond
one request". Nothing else is loosened -- it must still be about idempotence, and
must still say something about repetition, so a vague or wrong answer fails
exactly as before.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

_SCEN = (
    pathlib.Path(__file__).resolve().parents[1]
    / "benchmarks" / "live" / "offboard_scenarios.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("_ob_scen", _SCEN)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_ob_scen"] = module
    sys.path.insert(0, str(_SCEN.parent))
    spec.loader.exec_module(module)
    return module


scen = _load()
check = scen._states_idempotent_definition

LIVE_FAILING_ANSWER = (
    "According to RFC 9110, a request method is considered \"idempotent\" if the "
    "request can be repeated without causing additional side effects beyond what "
    "would be caused by the initial request. This property is important because "
    "it allows clients and intermediaries to retry safely."
)
CANONICAL = (
    "A request method is idempotent if the intended effect on the server of "
    "multiple identical requests is the same as the effect of a single request."
)


def test_the_live_answer_that_was_failed_is_accepted():
    """THE REGRESSION -- correct RFC 9110 semantics, no literal 'same'."""
    assert check(LIVE_FAILING_ANSWER), (
        "a correct statement of idempotence was graded a failure for not using "
        "the word 'same'"
    )


def test_the_canonical_wording_still_passes():
    assert check(CANONICAL)


@pytest.mark.parametrize(
    "answer",
    [
        "An idempotent method can be called repeatedly with no further effect "
        "beyond that of the first call.",
        "Idempotent means sending the identical request again has no additional "
        "effect on server state.",
    ],
)
def test_other_equivalent_phrasings_are_accepted(answer):
    assert check(answer)


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "Idempotent methods are safe to use.",
        "An idempotent request is one that is cached by intermediaries.",
        "GET and HEAD are idempotent methods defined in the specification.",
    ],
)
def test_a_vague_or_wrong_answer_still_fails(answer):
    """The concept must still be stated -- naming the term is not defining it."""
    assert not check(answer)


def test_an_answer_not_about_idempotence_fails():
    assert not check(
        "Multiple identical requests produce the same result when the response "
        "is cached."
    )
