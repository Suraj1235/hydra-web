"""A run that says it could not find the value was stamped `verified_success`.

MEASURED at HEAD, off-board suite, cold with `HYDRA_ARCHIVE_DB` pinned --
OB07_multi_source_standards, 40 steps:

    stop_reason = verified_success
    answer      = 'The content does not specify the number of characters defined
                   by the current Unicode standard. (source: www.unicode.org)

                   The content does not specify the number of top-level domains
                   in the official DNS root zone. (source: www.iana.org)'

Both sentences are refusals. Nothing in that answer is a value, and the run
announced it as VERIFIED. A caller doing the documented thing -- branching on the
run contract -- is told a run succeeded when it stated twice that it found
nothing. That is the worst outcome the vision names.

THE PHRASES ARE CALIBRATED ON CAPTURED ANSWERS, NEVER RECOLLECTION. An earlier
phrase list in this project was imagined and missed both real blockers. These
come from runs and from the code's own comments about runs:

    OB07  'The content does not specify the number of characters ...'
    OB08  'The retrieved content does not provide the current subscriber count ...'
    fetch_ladder.py:1949  '... content does not provide" it while the entry sat one link away'
    orchestrator.py:766   'the retrieved content does not provide ... "serendipity"'

THE BOUND, and it is what stops this becoming a blunt phrase ban: a run is empty
only when EVERY statement in the answer is a refusal. An answer that states a
value and then qualifies it -- "The price is $5, though the page does not
specify tax" -- carries a value and must survive untouched.

⚠ THE PREDICATE WAS NEVER THE BUG. `_run_came_back_empty` already returns True
for both answers below -- the tests pinning that passed the moment they were
written. The defect is the WIRING: `_merge_sub_runs` ends with

    "stop_reason": "verified_success" if succeeded else "no_route",

where `succeeded` is computed from each sub-run's STATUS and never from the
merged ANSWER. So the fan-out path -- the one a multi-source goal takes -- never
applies the guards the single-destination tail applies at orchestrator.py:6350.
Two paths out of a run, one of them guarded.

SEAM: `_apply_run_tail_guards` runs the SAME two owners the single-destination
tail runs, in the same order, on the merged result. No new predicate, no new
terminal -- `no_answer_found` already exists.
"""

from __future__ import annotations

from hydra_aci.runtime.orchestrator import (
    _apply_run_tail_guards,
    _run_came_back_empty,
)

UNICODE_GOAL = (
    "How many characters does the current Unicode standard define, and how many "
    "top-level domains are in the official DNS root zone?"
)

#: Verbatim from the failing OB07 run.
OB07_ANSWER = (
    "The content does not specify the number of characters defined by the "
    "current Unicode standard. (source: www.unicode.org)\n\n"
    "The content does not specify the number of top-level domains in the "
    "official DNS root zone. (source: www.iana.org)"
)

#: Verbatim from the failing OB08 run.
OB08_ANSWER = (
    "The retrieved content does not provide the current subscriber count for "
    "the r/AskReddit community."
)


def test_the_measured_refusal_is_not_a_verified_answer() -> None:
    """THE MEASURED CASE: two refusals, stamped verified_success."""
    assert _run_came_back_empty({"answer": OB07_ANSWER}, UNICODE_GOAL) is True


def test_a_single_stated_refusal_counts_too() -> None:
    """OB08's shape: one sentence, and it is a refusal."""
    goal = "What is the current subscriber count for r/AskReddit?"
    assert _run_came_back_empty({"answer": OB08_ANSWER}, goal) is True


def test_an_answer_that_states_a_value_survives_its_own_caveat() -> None:
    """THE BOUND. A value plus a qualification is an ANSWER, and demoting it
    would trade one silent wrongness for another."""
    answer = "The price is $5.00, though the page does not specify whether tax is included."

    assert _run_came_back_empty({"answer": answer}, "What is the price?") is False


def test_a_plain_answer_is_untouched() -> None:
    """THE CONTROL: without a refusal phrase nothing changes."""
    assert _run_came_back_empty(
        {"answer": "The Unicode standard defines 149,813 characters."},
        UNICODE_GOAL,
    ) is False


def test_a_refusal_among_real_values_is_still_an_answer() -> None:
    """A multi-part goal partly answered is partly answered -- the run found
    something, and throwing that away is a worse failure than reporting it."""
    answer = (
        "Unicode 15.1 defines 149,813 characters. (source: www.unicode.org)\n\n"
        "The content does not specify the number of top-level domains in the "
        "official DNS root zone. (source: www.iana.org)"
    )

    assert _run_came_back_empty({"answer": answer}, UNICODE_GOAL) is False


# --- the real seam: the fan-out path never ran the tail guards ---------------


def _fanout_result(answer: str) -> dict:
    """A merged fan-out result, shaped as `_merge_sub_runs` returns one."""
    return {
        "answer": answer,
        "status": "completed",
        "stop_reason": "verified_success",
        "results": [{"answer": answer}],
        "trace": [],
    }


def test_a_fanout_of_refusals_is_not_verified() -> None:
    """THE MEASURED CASE: OB07, 40 steps, two refusals, `verified_success`."""
    result = _apply_run_tail_guards(_fanout_result(OB07_ANSWER), UNICODE_GOAL)

    assert str(result.get("stop_reason")) != "verified_success", (
        "a run that stated twice that it found nothing still reports verified"
    )
    assert str(result.get("stop_reason")) == "no_answer_found", result.get("stop_reason")


def test_the_stated_refusal_is_kept_for_the_caller() -> None:
    """Demoting the VERDICT must not destroy the text: "I could not find it" is
    more useful to a calling agent than a blank, and it is what the run learned."""
    result = _apply_run_tail_guards(_fanout_result(OB07_ANSWER), UNICODE_GOAL)

    assert "does not specify" in str(result.get("answer") or "")


def test_a_fanout_that_answered_keeps_its_verdict() -> None:
    """THE BOUND. A real merged answer must be untouched, or this trades one
    silent wrongness for another."""
    answered = (
        "Unicode 15.1 defines 149,813 characters. (source: www.unicode.org)\n\n"
        "The root zone contains 1,592 top-level domains. (source: www.iana.org)"
    )

    result = _apply_run_tail_guards(_fanout_result(answered), UNICODE_GOAL)

    assert str(result.get("stop_reason")) == "verified_success"
    assert "149,813" in str(result.get("answer") or "")


def test_a_partly_answered_fanout_keeps_its_verdict() -> None:
    """Two sources, one answered: the run did work and must not be erased."""
    partial = (
        "Unicode 15.1 defines 149,813 characters. (source: www.unicode.org)\n\n"
        "The content does not specify the number of top-level domains in the "
        "official DNS root zone. (source: www.iana.org)"
    )

    result = _apply_run_tail_guards(_fanout_result(partial), UNICODE_GOAL)

    assert str(result.get("stop_reason")) == "verified_success"


def test_every_fanout_return_goes_through_the_tail_guards() -> None:
    """STRUCTURAL, because the defect was a MISSING CALL, not wrong logic.

    `_guard_run_answer`'s own docstring records the same lesson from a different
    function: "`_run_one_destination` has SIX returns, not the three I guarded by
    reading the code". A new `return` added to `_fan_out` would silently
    reintroduce exactly this bug, and no behavioural test would notice.

    LIVE EVIDENCE for the fix, OB07 before and after, cold with the archive
    pinned:

        before  stop_reason='verified_success'  answer = two refusals
        after   stop_reason='no_answer_found'   answer = two refusals (kept)
    """
    import inspect

    from hydra_aci.runtime.orchestrator import HydraOrchestrator

    source = inspect.getsource(HydraOrchestrator._fan_out)
    returns = [
        line.strip()
        for line in source.splitlines()
        if line.strip().startswith("return ")
    ]
    assert returns, "no return found in _fan_out; this guard has stopped working"
    # TWO returns are NOT run results and are excluded by name, not by loosening
    # the rule: both belong to the nested per-destination helper and produce a
    # sub-run OUTCOME that `_merge_sub_runs` then consumes -- `_run_one_destination`
    # for a sub-run that ran, and the bare exception for one that raised. Guarding
    # those would be guarding the wrong thing. Every OTHER return is the fan-out's
    # own result and must pass through the tail.
    sub_run_outcomes = ("_run_one_destination", "return exc")
    unguarded = [
        line
        for line in returns
        if "_apply_run_tail_guards" not in line
        and not any(marker in line for marker in sub_run_outcomes)
    ]
    assert not unguarded, (
        f"a _fan_out return bypasses the tail guards: {unguarded} -- a fan-out "
        "that skips them reports verified_success off sub-run STATUS alone"
    )
