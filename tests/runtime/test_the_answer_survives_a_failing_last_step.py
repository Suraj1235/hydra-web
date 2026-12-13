"""A run's answer must not be lost because its LAST step happened to fail.

MEASURED on R09, reproduced under the board's exact conditions (fresh temp
archive, max_steps=26, wall_budget_seconds=420 -- my earlier diagnostic used 8
steps and the shared warm archive and got a correct answer, which is why the
"fix" verified that way proved nothing):

    destinations: ('https://timeapi.io/api/Time/current/zone?timeZone=UTC',)
    [0] direct_fetch_data ok=False  "Path not found: currentDateTime"
    [1] direct_fetch_data ok=True   "Static app data query completed ..."
    [2] direct_fetch_data ok=True   "Static app data query completed ..."
    [3] direct_fetch_data ok=False  ''
    [4] direct_fetch_data ok=False  ''
    status: budget_exhausted  steps: 3
    answer: ''

The right endpoint was resolved and queried, and steps 1 and 2 SUCCEEDED with
the data in them. `_extract_answer` reads `results[-1]["answer"]` -- literally
the last entry -- and the last entries are failures carrying no answer at all.
So a run that retrieved what it was sent for reported nothing, and every
downstream consumer (the empty-answer recovery included) saw a blank.

This is not specific to a time goal or to `direct_fetch_data`. Any run whose
final step fails -- a timed-out scroll, a refused repeat read, a 404 on a
follow-up -- discards the answer earlier steps established. The tail of a history
is the most likely place for a failure, which makes this the worst possible
place to read from.

The last entry that ACTUALLY CARRIES an answer is the answer. Failed entries are
skipped rather than trusted to be answerless-but-latest.
"""
from __future__ import annotations

from hydra_aci.runtime.run_contract import _extract_answer


def _ok(answer=None, **extra):
    entry = {"tool": "direct_fetch_data", "success": True, "status": "success"}
    if answer is not None:
        entry["answer"] = answer
    entry.update(extra)
    return entry


def _failed(**extra):
    entry = {"tool": "direct_fetch_data", "success": False, "status": "failed"}
    entry.update(extra)
    return entry


def test_the_live_shape_keeps_the_answer():
    """Two successes carrying the answer, then two failures carrying nothing."""
    legacy = {"results": [
        _failed(),
        _ok(answer="The exact time in UTC is 10:33, read from timeapi.io."),
        _ok(),
        _failed(),
        _failed(),
    ]}
    assert _extract_answer(legacy) == (
        "The exact time in UTC is 10:33, read from timeapi.io."
    )


def test_the_latest_answer_still_wins():
    """Scanning backwards must not resurrect a stale earlier answer over a newer
    one -- the original behaviour is preserved wherever it was correct."""
    legacy = {"results": [
        _ok(answer="first"),
        _ok(answer="second"),
        _failed(),
    ]}
    assert _extract_answer(legacy) == "second"


def test_a_normal_run_is_unchanged():
    legacy = {"results": [_ok(), _ok(answer="the answer")]}
    assert _extract_answer(legacy) == "the answer"


def test_an_empty_string_answer_on_the_tail_is_still_honoured():
    """An explicit empty answer on the LAST entry is a statement, not an absence
    -- it must not cause a scan back to an older one."""
    legacy = {"results": [_ok(answer="older"), _ok(answer="")]}
    assert _extract_answer(legacy) == ""


def test_no_answer_anywhere_falls_through_to_the_error():
    legacy = {
        "results": [_failed(), _failed()],
        "error": {"message": "navigation refused"},
    }
    assert _extract_answer(legacy) == "navigation refused"


def test_nothing_at_all_returns_none():
    assert _extract_answer({"results": []}) is None
    assert _extract_answer({}) is None


def test_a_failed_entry_that_carries_an_answer_is_still_used():
    """CORRECTED after measurement. I first skipped failed entries outright, and
    eight existing tests failed -- correctly. The grounding-bounce path
    deliberately stamps a CORRECTED answer onto an entry it marks failed, and the
    anti-fabrication replacement depends on that entry being read.

    So the test is whether an entry CARRIES an answer, not whether it succeeded.
    The failing follow-ups in the R09 measurement carry no `answer` key at all,
    which separates the two cases without touching a working mechanism."""
    legacy = {"results": [
        _ok(answer="the fabricated answer was replaced"),
        _failed(answer="the grounded correction"),
    ]}
    assert _extract_answer(legacy) == "the grounded correction"
