"""A class whose driver never answered was scored as a capability failure.

MEASURED on an independent board run at `da32ada`, class C26:

    steps=0   wall=17.0s   tok=0   browser=True   trace=[]
    missing_bound_upload_evidence
    missing_compression_submission_evidence
    missing_browser_download_evidence
    run_not_completed

**Zero tokens.** The browser launched and the run ended before a single LLM
turn. The report that surfaced it drew the right inference -- "the driver was
never consulted, so this is a pre-loop abort" -- and then attributed it to
`7416c96` (wait for server work) and `82c210f` (verify a download by its bytes).

That attribution is impossible, and the zero-token fact is what disproves it:
both of those live inside `ActionExecutor.execute`, the tool dispatch, which
only runs once the driver has proposed a call. With no tokens spent, `execute`
was never entered, so neither commit's code could have run.

What zero tokens DOES mean is a degraded run -- the driver was unavailable for
that class. This project has been bitten by it twice before (a whole board
voided when `llm_policy` latched off the persistent claude-code session and
spawned a CLI per decision; a class reporting `steps=0, trace=[]` that had
actually been cancelled mid-work). The standing rule from both is "never score a
0-step class from a degraded run" -- and nothing enforced it, so the board
happily reported a harness failure as a capability failure and an outside reader
reasonably blamed two innocent commits.

`_require_a_driver()` only checks ONCE, before the board starts. It cannot see a
driver that dies on class 26 of 29.

Scored now as `unscored_driver_absent` -- neither a pass nor a capability
failure, the same treatment `unscored_verifier_blocked` already gives a class
whose ground-truth fetch was blocked. The number stops silently absorbing
harness faults, and the evidence says which it was.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

_BOARD = pathlib.Path(__file__).resolve().parents[1] / "benchmarks" / "realsite_board.py"


def _load():
    if "_board_driverless" in sys.modules:
        return sys.modules["_board_driverless"]
    spec = importlib.util.spec_from_file_location("_board_driverless", _BOARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_board_driverless"] = module
    sys.path.insert(0, str(_BOARD.parent.parent))
    spec.loader.exec_module(module)
    return module


def _run(**kw):
    """The token/step shape of a finished run, as the board sees it."""
    base = {"trace": [], "completion_tokens": 0, "prompt_tokens": 0}
    base.update(kw)
    return base


def test_the_measured_c26_shape_is_flagged():
    """THE REGRESSION -- steps=0, tok=0, browser launched, nothing attempted."""
    board = _load()
    assert board._run_had_no_driver(_run()) is True


def test_a_run_that_spent_tokens_is_never_flagged():
    """The common path must not move: any LLM turn at all means the driver was
    there, however badly the class then went."""
    board = _load()
    assert board._run_had_no_driver(_run(completion_tokens=129)) is False
    assert board._run_had_no_driver(_run(prompt_tokens=2)) is False


def test_a_run_that_took_steps_is_never_flagged():
    """Steps without recorded tokens still prove the driver ran -- some routes
    report token usage inconsistently, and a real attempt must never be
    discarded as a harness fault."""
    board = _load()
    assert board._run_had_no_driver(_run(trace=[{"action": "read_web_page"}])) is False


@pytest.mark.parametrize("run", [None, {}, {"trace": None}])
def test_a_malformed_run_record_is_not_flagged(run):
    """Absence of evidence is not evidence of a dead driver; only a run that
    positively shows zero of both counts."""
    board = _load()
    assert board._run_had_no_driver(run) is False


def test_the_unscored_kind_is_distinct_from_a_capability_fail():
    """It must not be `fail` (that is the capability verdict) and must not be
    `answered` (that would inflate the score)."""
    board = _load()
    assert board._DRIVER_ABSENT_KIND == "unscored_driver_absent"
    assert board._DRIVER_ABSENT_KIND not in {"fail", "answered", "dump_grep"}
