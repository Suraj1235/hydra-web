"""The board's scoring call must not time out and convert real work into a `fail`.

`run_one` wraps its own `derive_answer` in `wait_for(..., timeout=60)`. Measured in
isolation that call returns in 8.0-10.1s (median 8.4s, n=10 at a 12,142-char prompt),
so 60s looked generous. Under a full sequential 28-class board it is not.

Live evidence, board5 (Kimi, the clean run of the pair -- zero driver deaths):
  9 of 28 classes carried a derive_error, and TWO were outright `TimeoutError`:
    C16   3 steps,  41.9s  -> fail, derive_error=TimeoutError
    C17a 13 steps, 227.6s  -> fail, derive_error=TimeoutError
C16 is the proof that this corrupts verdicts rather than merely annotating them: it
was verified GENUINE in isolation the same day (57.7s, answered 1.0 km against OSRM
ground truth 1.0408). C17a is the form-fill class and had completed THIRTEEN steps.

Two attempts now run per scoring call (the 12KB window then a 24KB re-ask, added when
a ~10% single-call false-negative was measured), so the ceiling has to cover both
plus contention -- not one nominal call.

Raising a bound is normally a smell, so the justification is explicit: the cost is
paid ONLY on the pathological path, a board already spends 200-500s on its heavy
classes, and the alternative is silently scoring completed work as failure.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys


def _load_board():
    spec = importlib.util.spec_from_file_location(
        "_realsite_board_scoretimeout", "benchmarks/realsite_board.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_realsite_board_scoretimeout"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_scoring_timeout_covers_two_attempts_under_contention():
    board = _load_board()
    assert board._DERIVE_ANSWER_TIMEOUT_S >= 150, (
        "the scoring ceiling must cover two LLM attempts plus board contention; "
        f"got {board._DERIVE_ANSWER_TIMEOUT_S}s (60s timed out C16 and C17a live)"
    )


def test_a_slow_scoring_call_still_completes():
    """Reproduces the live shape: a call slower than the OLD 60s bound must survive."""
    board = _load_board()

    async def slow_derive(_sdk, _q, _rr):
        await asyncio.sleep(0.05)  # stands in for a call that used to exceed 60s
        return "Accenture in India - Custom Software Engineer", "synthesized"

    async def scenario():
        # Mirrors run_one's guard with the real ceiling.
        return await asyncio.wait_for(
            slow_derive(None, "q", {}), timeout=board._DERIVE_ANSWER_TIMEOUT_S
        )

    answer, kind = asyncio.run(scenario())
    assert kind == "synthesized" and "Accenture" in answer


def test_the_ceiling_is_still_bounded():
    """Guard: no ceiling at all would let one wedged scoring call stall a whole board."""
    board = _load_board()
    assert board._DERIVE_ANSWER_TIMEOUT_S <= 300, (
        f"unbounded-ish scoring ceiling: {board._DERIVE_ANSWER_TIMEOUT_S}s"
    )


def test_a_hard_timeout_salvages_published_progress():
    """A hard-killed class must report the steps it completed, not zeros.

    `run_one` wraps `sdk.run(...)` in `wait_for(..., timeout=spec.timeout_s + 90)`. On
    TimeoutError `run_result` stayed `{}`, so the class recorded steps=0, trace=[],
    browser_launched=None regardless of real progress -- live C17d ran ELEVEN steps in one
    run and recorded 0 in another that was hard-killed at 390s.

    The loop now publishes progress-so-far into the kernel session
    (`orchestrator.LOOP_PROGRESS_KEY`), which the harness still holds after the
    cancellation, so there is finally something to salvage.
    """
    board = _load_board()
    from hydra_aci.runtime import orchestrator as om

    class _Kernel:
        sessions = {"s1": {om.LOOP_PROGRESS_KEY: [
            {"tool": "navigate", "action": "navigate", "status": "success"},
            {"tool": "type", "action": "type", "status": "success"},
        ]}}

    class _Sdk:
        kernel = _Kernel()

    salvaged = board._salvage_partial_run(_Sdk())
    trace = salvaged.get("trace") or []
    assert len(trace) == 2, f"published progress was not salvaged: {salvaged}"
    assert salvaged.get("status") == "timeout", salvaged.get("status")


def test_salvage_returns_empty_when_nothing_was_published():
    """No invention: a run that truly did nothing still reports nothing."""
    board = _load_board()

    class _Sdk:
        class kernel:
            sessions = {"s1": {}}

    assert not (board._salvage_partial_run(_Sdk()).get("trace") or [])


def test_salvage_never_raises():
    board = _load_board()
    assert board._salvage_partial_run(None) == {} or isinstance(
        board._salvage_partial_run(None), dict)
