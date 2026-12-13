"""The board still called an anti-bot wall a "Ratified honest terminal".

The design rule is now explicit: **a wall is a DEFECT WITH A PATH, never an
honest terminal.** Three verifiers still wrote the older philosophy into their
evidence strings:

    C11  "... Ratified honest terminal -- the run was walled before a price ..."
    C17b "... Ratified honest terminal -- GitHub 403s /signup from this IP ..."
    C18  "... Ratified honest terminal -- the derived answer was model-fabricated"

An outside board reader flagged the contradiction, correctly: the memo says a
wall is a defect while the board's own evidence says it is a ratified terminal,
so the number means two different things depending which class you read.

The SCORE was never wrong -- all three already return not-a-pass. What was wrong
is that the wording marks the class CLOSED. "Ratified" and "terminal" both say
"this is settled, stop looking", and that framing is exactly what suppressed a
re-measurement for six days and let a ladder bug (a rung serving an empty
proxy envelope as content) hide behind an assumed IP wall.

Tested through the shared builder rather than by grepping the source: this
codebase has been burned by `inspect.getsource` assertions that pass while the
code takes a different path.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load():
    if "_board_wall" in sys.modules:
        return sys.modules["_board_wall"]
    spec = importlib.util.spec_from_file_location("_board_wall", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_board_wall"] = module
    sys.path.insert(0, str(_BOARD.parent.parent))
    spec.loader.exec_module(module)
    return module


CASES = [
    ("anti-bot challenge, datadome", "the run was walled before a price was reachable"),
    ("anti-bot signup", "the signup form was never reachable"),
    ("anti-bot IP reputation, DataDome", "the answer was not site-derived"),
]


@pytest.mark.parametrize("kind,detail", CASES)
def test_the_wall_is_not_called_a_terminal(kind, detail):
    """THE REGRESSION -- the wording marked these classes closed."""
    text = _load()._reach_blocked_evidence(kind, detail)
    lowered = text.lower()
    assert "honest terminal" not in lowered, text
    assert "ratified" not in lowered, text


@pytest.mark.parametrize("kind,detail", CASES)
def test_it_says_the_class_is_still_open(kind, detail):
    """The replacement has to carry the new rule, not merely drop the old word."""
    text = _load()._reach_blocked_evidence(kind, detail)
    assert "OPEN REACH DEFECT" in text, text


@pytest.mark.parametrize("kind,detail", CASES)
def test_it_still_says_this_is_not_a_pass(kind, detail):
    """The score never changed and the evidence must not start implying it did."""
    text = _load()._reach_blocked_evidence(kind, detail)
    assert "NOT a pass" in text, text


@pytest.mark.parametrize("kind,detail", CASES)
def test_the_specific_cause_survives(kind, detail):
    """Which wall, and what was reachable, is the diagnostic value -- a generic
    'blocked' string would be worse than what it replaces."""
    text = _load()._reach_blocked_evidence(kind, detail)
    assert kind in text, text
    assert detail in text, text
