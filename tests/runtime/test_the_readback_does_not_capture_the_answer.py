"""A page dump appended after the work must not become the run's answer.

Council ruling 4.3, confirmed empirically before this test was written:

    _derive_answer_from_evidence([real_answer_step, readback])
      REAL ANSWER WON   : False
      READBACK DUMP WON : True

`_derive_answer_from_evidence` (`orchestrator.py:2123`) scans `reversed(history)`
for the last successful entry carrying recognised evidence.
`_capture_completion_evidence` appends its entry LAST, marked
`status="success"`, `success=True`, with `result={"content": <the whole page>}` --
so since `dc08122` the produced-page dump outranks whatever the run actually
retrieved, on every run that reaches a completion exit.

Downstream, `_guard_run_answer` recognises a dump and blanks it, so the run ends
with `no_answer_found` while the real answer was sitting in the entry before.
That is the recorded "silent wrongness" shape: the run had the answer and served
nothing.

⚠ NOT A BLANKET SKIP, and this is the whole design.  For a pure ACTION goal
("submit the order") the produced page IS the evidence -- a short "Order
confirmed" is a legitimate answer, and `dc08122` exists precisely so a completed
checkout carries proof. So the rule is PREFERENCE, not exclusion: real retrieved
evidence wins when it exists; the readback still answers when it is all there is.

⚠ GROUNDING IS UNTOUCHED. `_grounding_bounce_reason(goal, answer, history)` reads
`history` directly, so the readback keeps grounding the run either way. Only the
choice of ANSWER changes.
"""

from __future__ import annotations

from hydra_aci.runtime.orchestrator import _derive_answer_from_evidence

_DUMP = "Skip to main content Home About Contact Privacy Cookie notice " * 12


def _readback(content: str = _DUMP) -> dict:
    """Exactly what `_capture_completion_evidence` appends."""
    return {
        "tool": "extract_page_content",
        "action": "extract_content",
        "args": {},
        "status": "success",
        "success": True,
        "readback": True,
        "result": {"content": content},
    }


def _retrieved(text: str) -> dict:
    return {"tool": "read_web_page", "status": "completed", "success": True,
            "output": {"content": text}}


def test_the_real_answer_beats_the_readback_dump() -> None:
    """THE DEFECT: the run retrieved the answer and served the page chrome."""
    answer = _derive_answer_from_evidence([_retrieved("the population of France is 68.4 million"), _readback()])

    assert answer is not None
    assert "68.4 million" in answer, answer
    assert "Skip to main content" not in answer


def test_the_newest_real_evidence_still_wins() -> None:
    """THE BOUND on the preference: skipping the readback must not resurrect a
    stale earlier step over a newer real one."""
    history = [_retrieved("the OLD value is 1"), _retrieved("the NEW value is 2"), _readback()]
    answer = _derive_answer_from_evidence(history)

    assert "NEW value is 2" in (answer or ""), answer


def test_an_action_only_run_still_answers_from_the_produced_page() -> None:
    """THE OTHER BOUND, and why this is a preference and not an exclusion.
    `dc08122` exists so a completed checkout carries proof of its confirmation
    page. A pure action goal has no other evidence, and must not lose it."""
    answer = _derive_answer_from_evidence([_readback("Order confirmed. Your reference is A-4417.")])

    assert answer is not None, "the action run lost the only evidence it had"
    assert "A-4417" in answer, answer


def test_a_failed_step_does_not_beat_the_readback() -> None:
    """Pre-existing contract preserved: failed entries are skipped entirely."""
    failed = {"tool": "read_web_page", "status": "failed", "success": False,
              "output": {"content": "404 Not Found"}}
    answer = _derive_answer_from_evidence([failed, _readback("Order confirmed A-1")])

    assert "A-1" in (answer or ""), answer
    assert "404" not in (answer or "")


def test_no_evidence_at_all_is_still_none() -> None:
    """The honest null-answer path is preserved."""
    assert _derive_answer_from_evidence([]) is None
    assert _derive_answer_from_evidence([{"tool": "x", "status": "failed", "success": False}]) is None


def test_a_run_with_no_readback_is_unchanged() -> None:
    """The common path must not move."""
    history = [_retrieved("first"), _retrieved("second")]
    assert "second" in (_derive_answer_from_evidence(history) or "")
