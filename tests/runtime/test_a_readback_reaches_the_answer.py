"""The run watched the page, saw the answer, and handed back nothing.

MEASURED LIVE, k=3, `sdk.run(<fill-and-submit goal>, https://httpbin.org/forms/post)`:

    run 1   answer = a dump of the PRE-SUBMIT form   stop=policy_reported_done_unverified
    run 2   answer = ''                              stop=no_answer_found
    run 3   answer = ''                              stop=no_answer_found

and in every one of them the page the submit PRODUCED was sitting in the result:

    res['trace'][3]['result']['post_action_evidence']['page_says_after_action']
      -> '{ "args": {}, "data": "", "files": {}, "form": { "custname": "Ada Lovelace", ...

240 characters of httpbin's own echo -- the literal proof the submission landed,
carrying the value that was typed -- while `answer` was the empty string. The
readback mechanism works; its result never reached the channel a caller reads.

⚠ THE GUARD SCORED THIS GREEN. `live_guard`'s readback axis greps `str(res)`,
which includes the whole trace, so it PASSED on evidence buried in a step while
the answer was empty. An instrument that reads a different field than the caller
does cannot see this defect -- the third time in this repo that computing
evidence was mistaken for delivering it.

WHY HERE. `_guard_run_answer` is the owner that already decides what a finished
run's answer is: it blanks a page dump and lets the terminal be restamped. The
rescue belongs beside that decision, not in a fourth place -- and because the
call at orchestrator.py:6331 runs BEFORE the `no_answer_found` stamp at :6351,
supplying an answer here means the existing owner simply never stamps it. No new
terminal, no new vocabulary.

THE BOUNDS. The rescue never overrides a real answer, never invents one when
there was no readback, and is capped so it cannot become the very page dump the
guard exists to reject.
"""

from __future__ import annotations

from hydra_aci.runtime.orchestrator import (
    _STATED_ANSWER_MAX_CHARS,
    _guard_run_answer,
    _is_dump_answer,
)

GOAL = (
    "On https://httpbin.org/forms/post enter customer name 'Ada Lovelace', "
    "telephone '5551234', then submit the order."
)

#: Trimmed from the real 240-char observation the live runs carried.
ECHO = (
    '{ "args": {}, "data": "", "files": {}, "form": { "comments": "", '
    '"custemail": "", "custname": "Ada Lovelace", "custtel": "5551234" }, '
    '"url": "https://httpbin.org/post" }'
)


def _result(answer, *, readback: str | None = ECHO) -> dict:
    """A finished run shaped like the live one this test was written from."""
    step: dict = {"tool": "click_submit_order", "result": {}}
    if readback is not None:
        step["result"] = {"post_action_evidence": {"page_says_after_action": readback}}
    return {
        "answer": answer,
        "status": "completed",
        "run_status": "partial",
        "stop_reason": "no_answer_found",
        "trace": [{"tool": "navigate", "result": {}}, step],
        "results": [{"answer": answer}],
    }


def test_an_observed_readback_becomes_the_answer() -> None:
    """THE MEASURED CASE: answer='' beside 240 chars of the produced page."""
    result = _guard_run_answer(_result(""), GOAL)

    answer = str(result.get("answer") or "")
    assert answer, "the run held the produced page and still answered nothing"
    assert "Ada Lovelace" in answer, answer[:200]
    assert '"form"' in answer, (
        "the server-only token is missing, so this is not the produced page"
    )


def test_a_dump_of_the_wrong_page_is_replaced_by_the_produced_one() -> None:
    """Run 1's shape: the answer was the PRE-SUBMIT form, pasted whole."""
    form_dump = "Customer name:\nTelephone:\nE-mail address:\nPizza Size\n" * 40
    assert _is_dump_answer(form_dump), "fixture is not a dump; the test proves nothing"

    result = _guard_run_answer(_result(form_dump), GOAL)

    answer = str(result.get("answer") or "")
    assert "Ada Lovelace" in answer, answer[:200]
    assert "Pizza Size" not in answer, "the pre-submit form survived as the answer"


def test_the_terminal_stops_claiming_there_was_no_answer() -> None:
    """A run that now delivers an answer must not also report finding none."""
    result = _guard_run_answer(_result(""), GOAL)

    assert str(result.get("stop_reason") or "").lower() != "no_answer_found", (
        "the result carries an answer and a terminal saying it found none"
    )


def test_the_rescue_invents_nothing_when_nothing_was_observed() -> None:
    """THE CONTROL, and it is what makes the tests above mean anything: with no
    readback the guard behaves exactly as before."""
    result = _guard_run_answer(_result("", readback=None), GOAL)

    assert str(result.get("answer") or "") == ""
    assert str(result.get("stop_reason") or "").lower() == "no_answer_found"


def test_a_real_answer_is_never_overridden() -> None:
    """The readback is a LAST resort. A run that stated a real answer keeps it."""
    result = _guard_run_answer(_result("The order was accepted, reference 41B."), GOAL)

    answer = str(result.get("answer") or "")
    assert "41B" in answer, f"a real answer was replaced by the readback: {answer[:160]}"


def test_the_rescue_cannot_become_a_dump() -> None:
    """It is bounded, or it reintroduces exactly what this guard exists to stop."""
    huge = '{ "form": { "custname": "Ada Lovelace" }, "filler": "' + ("x" * 20_000) + '" }'

    result = _guard_run_answer(_result("", readback=huge), GOAL)

    answer = str(result.get("answer") or "")
    assert len(answer) <= _STATED_ANSWER_MAX_CHARS, len(answer)
    assert not _is_dump_answer(answer), "the rescue produced a page dump"


def test_the_answer_is_mirrored_where_callers_read_it() -> None:
    """`results[-1]['answer']` is the other place a caller looks; the existing
    guard already keeps the two in step and the rescue must not break that."""
    result = _guard_run_answer(_result(""), GOAL)

    mirrored = [
        str(e.get("answer") or "")
        for e in (result.get("results") or [])
        if isinstance(e, dict) and isinstance(e.get("answer"), str)
    ]
    assert any("Ada Lovelace" in m for m in mirrored), mirrored

def test_the_submit_path_stores_its_readback_under_its_own_key() -> None:
    """`submit_form` is EXCLUDED from the click writer on purpose -- both use
    `_changed_text_segment` and one must not append it twice -- so it stores the
    page's reply under `page_says_after_submit` instead.

    MEASURED: reading only the click key left the fill-and-submit path, which is
    the shape a form goal most often takes, answering with the PRE-SUBMIT page.
    A second key for one fact is invisible to anything told about the first.
    """
    result = {
        "answer": "",
        "status": "completed",
        "run_status": "partial",
        "stop_reason": "no_answer_found",
        "trace": [
            {
                "tool": "submit_form_submit_order",
                "result": {"post_action_evidence": {"page_says_after_submit": ECHO}},
            }
        ],
        "results": [{"answer": ""}],
    }

    guarded = _guard_run_answer(result, GOAL)

    answer = str(guarded.get("answer") or "")
    assert "Ada Lovelace" in answer, (
        f"the submit path's readback did not reach the answer: {answer[:160]!r}"
    )
