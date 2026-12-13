"""The completion readback appends last, so it became the run's `data`.

MEASURED LIVE against `https://httpbin.org/forms/post` (the real readback axis's
own run), 7 steps, `stop_reason=verified_success`:

    [6] tool='click_submit_order'    output=dict(1039)  result=dict(1039)
    [7] tool='extract_page_content'  output=NoneType(0) result=dict(1456)   <-- readback

`_capture_completion_evidence` (`orchestrator.py:4301`) appends its entry with
`result` but no `output`. `_extract_data` (`run_contract.py:177-183`) reads
exactly `results[-1].get("output")` -- the TAIL only -- so **`data` is `None` on
every run where the completion capture fires**, which is every run that reaches a
completion exit. The payload the run actually retrieved is still sitting in entry
[6]; nothing is lost, it is simply not looked at.

⚠ THE OWNER OF THIS RULE ALREADY EXISTS, FOUR LINES ABOVE. `_extract_answer`
(`run_contract.py:164-168`) walks `reversed(results)` for the first entry that
CARRIES an answer, and its docstring describes this identical failure:

    "Any run whose final step fails (a timed-out scroll, a refused repeat read,
     a 404 on a follow-up) lost whatever the earlier steps established."

A readback appended after the work is the same shape as a failed follow-up: a
trailing entry that carries no payload. So this reuses that rule rather than
inventing a second one, and deliberately keeps its "presence, not success" test
-- an entry that failed may still carry the data, and skipping failed entries
outright is recorded as having broken eight tests.

⚠ NOT CHANGED: `data` stays `None` when nothing carries an `output` at all. That
is an honest absence, and the vision prefers nothing to garbage.
"""

from __future__ import annotations

from hydra_aci.runtime.run_contract import _extract_data


def _readback_entry() -> dict:
    """Exactly what `_capture_completion_evidence` appends (orchestrator.py:4330)."""
    return {
        "tool": "extract_page_content",
        "status": "success",
        "success": True,
        "result": {"content": "the produced page's text"},
    }


def test_the_readback_does_not_erase_the_runs_data() -> None:
    """THE DEFECT: the payload is in the run and `data` came back None."""
    legacy = {
        "results": [
            {"tool": "click_submit_order", "output": {"form": {"custname": "Ada"}}},
            _readback_entry(),
        ]
    }
    assert _extract_data(legacy) == {"form": {"custname": "Ada"}}


def test_the_newest_output_still_wins() -> None:
    """THE BOUND. Walking backwards must not resurrect a stale earlier payload
    when a later one exists."""
    legacy = {
        "results": [
            {"tool": "a", "output": {"n": 1}},
            {"tool": "b", "output": {"n": 2}},
            _readback_entry(),
        ]
    }
    assert _extract_data(legacy) == {"n": 2}


def test_a_run_with_no_readback_is_unchanged() -> None:
    """The common path must not move."""
    legacy = {"results": [{"tool": "a", "output": {"n": 1}}, {"tool": "b", "output": {"n": 2}}]}
    assert _extract_data(legacy) == {"n": 2}


def test_an_entry_that_failed_can_still_carry_the_data() -> None:
    """Reuses `_extract_answer`'s deliberate rule: the test is whether an entry
    CARRIES a payload, not whether it succeeded. Skipping failed entries broke
    eight tests there, and correctly so."""
    legacy = {
        "results": [
            {"tool": "a", "status": "failed", "success": False, "output": {"n": 1}},
            _readback_entry(),
        ]
    }
    assert _extract_data(legacy) == {"n": 1}


def test_nothing_carrying_an_output_is_still_none() -> None:
    """An honest absence. Serve nothing rather than garbage."""
    assert _extract_data({"results": [_readback_entry()]}) is None
    assert _extract_data({"results": []}) is None
    assert _extract_data({}) is None


def test_a_falsy_output_is_still_an_output() -> None:
    """An empty list is a STATEMENT that the page had no rows -- not an absence.
    Testing presence of the key, not truthiness of the value, is what keeps
    those apart."""
    legacy = {"results": [{"tool": "a", "output": []}, _readback_entry()]}
    assert _extract_data(legacy) == []
