"""A run that states nothing must not report the contract's highest verdict.

MEASURED live, k=3 against https://httpbin.org/forms/post:

    run 2: status=completed  stop_reason=no_answer_found  run_status=verified  answer=""
    run 3: status=completed  stop_reason=no_answer_found  run_status=verified  answer=""

`_guard_run_answer` (orchestrator.py:1068) blanks a page-dump answer and demotes
`stop_reason` from `verified_success` to `no_answer_found` -- its own comment
says "the CLAIM is corrected too". But `run_status`, the run contract's own enum
and the field callers are told to branch on, is stamped ONCE by
`merge_legacy_run_result` inside `_agent_loop`, which has already returned by the
time the guard runs on the main tail (orchestrator.py:5823). So the demotion
reached `stop_reason` and left `run_status: "verified"` standing beside an EMPTY
answer.

That is the worst outcome this project recognises: a caller doing the documented
thing is told a run with no answer was verified.

⚠ THIS IS THE THIRD APPEARANCE OF ONE SHAPE -- a demotion that reaches one field
and not the other. `73c53a1` made `completed -> VERIFIED` require
`stop_reason == "verified_success"`, which fixes it only when the demotion
happens BEFORE the stamp. The recovery composer needed the same restamp. Here the
main path needs it. The lesson recorded then holds now: fixing "X must not
inherit Y" means every field Y, on every path.

⚠ THE BOUND: a run that genuinely verified, with a real answer, must keep
`verified`. Curing an over-claim must not manufacture an under-claim.
"""

from __future__ import annotations

from hydra_aci.runtime.orchestrator import _guard_run_answer

_GOAL = "What is the price of the first book?"
_DUMP = (
    "Books to Scrape\n"
    + "\n".join(f"* Category {i} nav chrome row" for i in range(60))
    + "\nHome | About | Contact | Subscribe\n"
)


def _merged(answer: str) -> dict:
    """The shape the main tail really guards: already through
    `merge_legacy_run_result`, so it carries the canonical stamp."""
    return {
        "status": "completed",
        "stop_reason": "verified_success",
        "run_status": "verified",
        "recoverable": False,
        "steps": 4,
        "answer": answer,
        "results": [{"answer": answer}],
        "verification": {"passed": True},
    }


def test_a_blanked_answer_is_not_a_verified_run() -> None:
    """THE MEASURED CASE."""
    result = _merged(_DUMP)

    _guard_run_answer(result, _GOAL)

    assert result["answer"] == "", "the guard did not blank the dump"
    assert result["stop_reason"] == "no_answer_found"
    assert result["run_status"] != "verified", (
        "an empty answer still reports the contract's highest verdict, so a "
        "caller branching on run_status is told nothing was wrong"
    )


def test_the_two_verdict_fields_agree_after_the_demotion() -> None:
    result = _merged(_DUMP)

    _guard_run_answer(result, _GOAL)

    assert (result["stop_reason"] == "verified_success") == (
        result["run_status"] == "verified"
    )


def test_a_real_answer_keeps_its_verdict() -> None:
    """THE BOUND. Curing an over-claim must not manufacture an under-claim."""
    good = "The first book, A Light in the Attic, is priced at 51.77."
    result = _merged(good)

    _guard_run_answer(result, _GOAL)

    assert result["answer"] == good
    assert result["stop_reason"] == "verified_success"
    assert result["run_status"] == "verified"


def test_a_more_specific_terminal_is_not_overwritten() -> None:
    """A run that already reported a wall or an exhausted budget keeps that
    reason -- it says more than "no answer" -- and its verdict follows it."""
    result = _merged(_DUMP)
    result["stop_reason"] = "wall_budget_exhausted"
    result["status"] = "wall_budget_exhausted"

    _guard_run_answer(result, _GOAL)

    assert result["stop_reason"] == "wall_budget_exhausted"
    assert result["run_status"] != "verified"


def test_an_unmerged_result_is_left_without_a_verdict() -> None:
    """The guard also runs on dicts that have not been through the merge yet.
    It must not invent a canonical field the merge is about to compute."""
    result = {
        "status": "completed",
        "stop_reason": "verified_success",
        "answer": _DUMP,
        "results": [{"answer": _DUMP}],
    }

    _guard_run_answer(result, _GOAL)

    assert "run_status" not in result
    assert result["stop_reason"] == "no_answer_found"
