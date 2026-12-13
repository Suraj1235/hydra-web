"""The board's scoring call gets a second chance when a bigger window can't help.

`derive_answer` re-asks with a larger findings window when the model reports the
answer absent. But it breaks out of that loop the moment the findings already fit
inside the current window -- "a bigger window cannot contain more than we already
showed it" -- which is sound for a WINDOW problem and wrong for a MODEL problem.
Those are different failures wearing the same reply.

Measured, not assumed: 10 calls through the keyless adapter with a 12,142-char
prompt whose answer was literally present ("The server returned HTTP status 200.")
returned ok=9, EMPTY=0, NO ANSWER FOUND=1 -- a ~10% false-negative rate, median
8.4s. The comment in `derive_answer` claims the call is "NOT flaky", measured 3/3;
at a 10% rate, three trials miss it 73% of the time.

Why it matters more than it looks: a false negative here does not lose an answer,
it DEMOTES A WHOLE CLASS -- `raw_evidence` scores as `dump_grep`, which is excluded
from `genuine_pass`, the headline capability number. Short structured answers are
hit hardest because their findings always fit the first window, so they get exactly
one attempt: live C5 (a single timestamp) scored `dump_grep` on board_A and
`answered` on re-probe with no code change between. Across 28 classes a 10% rate
demotes ~3 classes per board as pure scoring noise.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys

import pytest


def _load_board():
    """Import benchmarks/realsite_board.py by path.

    It is a script (argparse at module scope, not a package member), so it has no
    importable dotted name. Registering it in sys.modules before exec is required:
    without it, dataclass field resolution looks up its own module and finds None.
    """
    spec = importlib.util.spec_from_file_location(
        "_realsite_board_under_test", "benchmarks/realsite_board.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_realsite_board_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


# Comfortably inside the 12000 first window, so a bigger window provably adds
# nothing -- this is exactly the shape that currently gets a single attempt.
_FINDINGS = "The server responded and the recorded HTTP status was 200. " * 12


def _run_result():
    return {"results": [{"output": {"content": _FINDINGS}}]}


def test_false_negative_is_retried_when_a_bigger_window_cannot_help(monkeypatch):
    board = _load_board()
    from hydra_aci import llm_policy

    calls: list[str] = []

    async def flaky(prompt, *, vault=None):
        calls.append(prompt)
        # First reply is the measured false negative; the answer IS in the window.
        return "NO ANSWER FOUND" if len(calls) == 1 else "The HTTP status was 200."

    monkeypatch.setattr(llm_policy, "async_call_llm", flaky)
    answer, kind = asyncio.run(
        board.derive_answer(None, "what HTTP status did the server return?", _run_result())
    )

    assert len(calls) >= 2, (
        "the scoring call was not retried, so a 10%-rate false negative demotes the "
        f"class outright; attempts={len(calls)}"
    )
    assert kind == "synthesized", f"expected a recovered answer, got {kind!r}: {answer[:120]!r}"
    assert "200" in answer


def test_a_genuinely_absent_answer_still_reports_no_answer(monkeypatch):
    """The retry must not invent a pass when the answer really is missing.

    This is the guard on the fix: retrying a model that keeps saying NO ANSWER FOUND
    must still end in `raw_evidence`, or the retry would convert honest
    answer-absent scoring into a false positive -- the opposite and worse failure.
    """
    board = _load_board()
    from hydra_aci import llm_policy

    calls: list[str] = []

    async def always_absent(prompt, *, vault=None):
        calls.append(prompt)
        return "NO ANSWER FOUND"

    monkeypatch.setattr(llm_policy, "async_call_llm", always_absent)
    _answer, kind = asyncio.run(
        board.derive_answer(None, "what is the airspeed of an unladen swallow?", _run_result())
    )

    assert kind == "raw_evidence"
    assert board._LAST_DERIVE_NOTE, "a demotion must still name its cause"
    # Bounded: a retry loop that never stops would burn the class's wall budget.
    assert len(calls) <= 4, f"unbounded retry: {len(calls)} attempts"


@pytest.mark.parametrize("reply", ["", "   "])
def test_an_empty_reply_is_also_retried(monkeypatch, reply):
    """Empty measured 0/10, but it shares the same single-attempt path.

    Not speculative coverage: if it ever does occur it demotes a class identically,
    and the retry that fixes the false negative covers it for free.
    """
    board = _load_board()
    from hydra_aci import llm_policy

    calls: list[str] = []

    async def empty_then_answer(prompt, *, vault=None):
        calls.append(prompt)
        return reply if len(calls) == 1 else "The HTTP status was 200."

    monkeypatch.setattr(llm_policy, "async_call_llm", empty_then_answer)
    answer, kind = asyncio.run(
        board.derive_answer(None, "what HTTP status did the server return?", _run_result())
    )
    assert kind == "synthesized", f"got {kind!r} after {len(calls)} attempt(s)"
    assert "200" in answer
