"""C4 was graded by the substring "3.".

The goal is "What is the latest stable Python version, per python.org?" and the
verifier was `make_contains_verifier(["3."])`. Two characters. They appear in
any version string at all, in "3. Downloads" list numbering, in "$3.50", and in
a sentence that simply ends a clause after a 3.

Last of the six flagged by the audit in `hydra-contains-verifier-audit`, after
C14 (60cd9d7), C20 (b05ebf6), C25 (6658271), C5 and C21.

Graded now on the claim: a real Python version, `3.<minor>` with an optional
patch. Deliberately NOT pinned to today's exact release -- python.org moves, and
a checker that needs editing every six weeks becomes another source of false
failures. `3.9`-and-up keeps it honest without pinning: an answer citing Python
2.x or "3." alone is not the latest stable version.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys

import pytest

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load():
    if "_board_c4" in sys.modules:
        return sys.modules["_board_c4"]
    spec = importlib.util.spec_from_file_location("_board_c4", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_board_c4"] = module
    sys.path.insert(0, str(_BOARD.parent.parent))
    spec.loader.exec_module(module)
    return module


def _verify(answer: str) -> bool:
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C4")
    ok, _ = asyncio.run(spec.verifier(answer, {}))
    return bool(ok)


@pytest.mark.parametrize(
    "answer",
    [
        "The latest stable Python version is 3.13.7.",
        "Python 3.14 is the current stable release per python.org.",
        "3.13.2",
        "python.org lists 3.12.4 as the latest stable release.",
    ],
)
def test_a_real_version_passes(answer):
    assert _verify(answer), answer


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "3. Download the installer from the Downloads page.",
        "The download costs $3.50 in some regions.",
        "I could not determine the version. Step 3. Try again.",
        "Python 2.7 was the version I found.",
    ],
)
def test_a_bare_three_dot_no_longer_passes(answer):
    """THE REGRESSION -- every one of these satisfied `contains(["3."])`."""
    assert not _verify(answer), answer


def test_the_check_is_not_pinned_to_one_release():
    """python.org moves; a checker needing an edit every six weeks would become
    its own source of false failures."""
    assert _verify("Python 3.13.7")
    assert _verify("Python 3.20.0")


def test_the_verifier_still_marks_itself_dump_greppable():
    board = _load()
    spec = next(t for t in board.build_tasks() if t.n == "C4")
    assert getattr(spec.verifier, "is_contains_verifier", False) is True
