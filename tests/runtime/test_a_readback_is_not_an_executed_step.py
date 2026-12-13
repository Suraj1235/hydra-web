"""Hydra's own readback must not count as work Hydra did.

`_capture_completion_evidence` (`orchestrator.py:4301`) appends a synthetic entry
at every completion exit:

    {"tool": "extract_page_content", "status": "success", "success": True, ...}

`_executed_tool_step_count` (`orchestrator.py:2608`) counts any entry with
`success is not False`, `status != "failed"` and `tool not in (None, "", "done")`.
The readback entry satisfies **all three**, so Hydra's own observation is counted
as a tool the run executed.

That defeats the guard directly below it, whose own comment states the danger
(`orchestrator.py:7714-7727`):

    "a run that refused ONE action and then immediately said 'done' has a
     non-empty history and ZERO executed tools ... that proxy would report such
     a run 'completed' with steps=0 -- a false success."

`succeeded` is gated on `_executed_tool_step_count(history) > 0`. With the
readback appended, a run that executed nothing reaches count == 1 and can report
completed. The guard was defeated by the fix that landed after it.

It also converts `no_tools_executed` -> NEEDS_CLARIFICATION (actionable: the run
tells you it could not start) into something that looks like progress.

⚠ ONE RULE, TWO SITES. `_any_tool_executed` (`orchestrator.py:2543`) is the same
predicate in boolean form -- its docstring says "same definition as
_executed_tool_step_count" -- and is used to tell a premature stop from an honest
couldn't-find-it. Fixing only the counter would leave the twin disagreeing with
it, which is precisely the guard-interaction failure this repo keeps recording.

⚠ NOT a fix to the readback itself: the entry SHOULD be in `history` -- the
grounding path and answer derivation both read it. It just is not a step the run
performed.
"""

from __future__ import annotations

from hydra_aci.runtime.orchestrator import _any_tool_executed, _executed_tool_step_count


def _readback_entry() -> dict:
    """Exactly what `_capture_completion_evidence` appends (orchestrator.py:4330)."""
    return {
        "tool": "extract_page_content",
        "action": "extract_content",
        "args": {},
        "status": "success",
        "success": True,
        "result": {"content": "the produced page's text"},
        "readback": True,
    }


def _refusal_entry() -> dict:
    """A synthetic guard refusal -- already correctly excluded."""
    return {"tool": "done", "status": "failed", "success": False}


def test_a_run_that_executed_nothing_still_counts_zero() -> None:
    """THE DEFECT: the readback made a zero-work run look like it did one step."""
    history = [_refusal_entry(), _readback_entry()]
    assert _executed_tool_step_count(history) == 0


def test_the_boolean_twin_agrees() -> None:
    """One rule, two sites. A disagreeing twin is how guards interact badly."""
    history = [_refusal_entry(), _readback_entry()]
    assert _any_tool_executed(history) is False


def test_real_work_is_still_counted() -> None:
    """THE BOUND. Excluding too much would hide genuine work and turn real
    successes into premature-stop reports."""
    history = [
        {"tool": "input_customer_name", "status": "completed", "success": True},
        {"tool": "click_submit_order", "status": "completed", "success": True},
        _readback_entry(),
    ]
    assert _executed_tool_step_count(history) == 2
    assert _any_tool_executed(history) is True


def test_an_ordinary_extract_page_content_call_still_counts() -> None:
    """THE SHARP EDGE: the driver may legitimately call `extract_page_content`
    itself. Excluding by TOOL NAME would silently stop counting a real read the
    driver asked for. The marker is the flag the capture stamps, not the name."""
    history = [{"tool": "extract_page_content", "status": "success", "success": True}]
    assert _executed_tool_step_count(history) == 1
    assert _any_tool_executed(history) is True


def test_a_history_of_only_a_readback_is_zero() -> None:
    assert _executed_tool_step_count([_readback_entry()]) == 0
    assert _any_tool_executed([_readback_entry()]) is False
