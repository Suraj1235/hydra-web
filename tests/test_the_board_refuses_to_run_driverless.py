"""A driverless board scores page dumps as correct. It must refuse to run.

MEASURED this session, and it nearly became a false green. `realsite_board.py`
was run for C7 in a shell that had not exported GEMINI_API_KEY:

    correct: 1          <- the number a reader looks at
    genuine_pass: 0
    dump_grep_pass: 1
    derive_failed_classes: {'C7': 'inner-llm raised RuntimeError: No LLM driver
                            configured (set GEMINI_API_KEY / OPENAI_API_KEY ...'}

With no driver the run cannot decide anything, so it returns the fetched page
verbatim at 1 step -- and a raw MDN page contains every keyword the C7 contract
check looks for. The board reported `correct: True` for a page dump. Re-run with
the key, the same class returned a real sentence and `genuine_pass: 1`.

`realworld_suite.py` and `offboard_suite.py` both hard-gate on this, with a
docstring explaining that a driverless run "does not fail honestly". The board
-- the most-cited harness of the three -- had no such gate at all.

This is a MEASUREMENT-INTEGRITY defect, not a capability one, and it is the
worst kind: it produces a plausible number in the direction you were hoping for.
A harness that can silently score nothing as something invalidates every
comparison drawn from it.

Refusing is the right response rather than warning: a warning scrolls past in a
40-minute board, and the resulting summary.json outlives the terminal it was
printed in.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load_board():
    spec = importlib.util.spec_from_file_location("_rsb_gate", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_rsb_gate"] = module
    spec.loader.exec_module(module)
    return module


board = _load_board()


def test_the_board_has_a_driver_gate():
    assert hasattr(board, "_require_a_driver"), (
        "realsite_board.py has no driver hard-gate -- a keyless run scores page "
        "dumps as correct (measured: correct=1, genuine_pass=0, dump_grep_pass=1)"
    )


def test_it_refuses_when_no_driver_is_configured(monkeypatch):
    """The gate must ABORT, not warn -- a warning scrolls past in a 40-minute
    board and summary.json outlives the terminal."""
    from hydra_aci import llm_policy

    monkeypatch.setattr(llm_policy, "has_llm_key", lambda: False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(board, "_driver_key_from_registry", lambda: None, raising=False)

    try:
        board._require_a_driver()
    except SystemExit as exc:
        assert "driver" in str(exc).lower() or "llm" in str(exc).lower(), str(exc)
    else:
        raise AssertionError("a keyless board did not refuse to run")


def test_it_proceeds_when_a_driver_is_present(monkeypatch):
    """The gate must not block a properly configured run."""
    from hydra_aci import llm_policy

    monkeypatch.setattr(llm_policy, "has_llm_key", lambda: True)
    board._require_a_driver()  # must not raise
