"""VERIFIED must mean the ANSWER was checked, not that the trace ran cleanly.

MEASURED LIVE, four runs of one goal against https://example.com/:

    answer='3.13'  passed=True   reason='deterministic evidence found'
                   evidence=['semantic_extract.extracted_data']   -> VERIFIED
    answer='738'   passed=False  reason='trace entry 0 failed'     -> PARTIAL
    answer='738'   passed=False                                    -> PARTIAL

The goal asked which PEP is titled "Adding Android as a supported platform".
738 is right; 3.13 is a Python version. **The wrong answer was the one stamped
verified.**

⚠ THE CAUSE IS STRUCTURAL, NOT A SCORING ACCIDENT. `TraceVerifier.verify(trace)`
never receives the answer at all (verifier.py:212-250): it walks the trace, and
if ANY entry yields an evidence name it returns
`passed=True, reason="deterministic evidence found"`. So `verification.passed`
means "the trace ran cleanly and some step produced evidence" -- it CANNOT mean
"the answer is right". `_map_legacy_status` then promotes exactly that to
`RunStatus.VERIFIED`, which is the headline capability claim.

The loop already refuses to certify the neighbouring case: a value-seeking goal
whose final answer is EMPTY is demoted to `policy_reported_done_unverified`,
because "clicked and verified the nav but never stated the value" is a hollow
success. An answer that is PRESENT but ungrounded is the same hollowness with a
number in it -- and worse, because it looks like an answer.

`_answer_grounded_in_evidence` is the named owner and is ALREADY used in-loop by
`_grounding_bounce_reason` to bounce exactly this ("a value it states does not
appear in any tool output above"). But that is a STEER: it re-prompts, and a
driver that repeats itself is eventually accepted. Nothing re-checked it at the
verdict.

⚠ THE BOUNDS, and they are why this is narrow:
  * a GROUNDED answer still earns verified_success;
  * an ACTION goal with no textual answer still earns it -- the verifier
    recognises non-textual evidence (a click's post_action_evidence, a saved
    screenshot path) and gating those on text was already measured as a
    regression;
  * grounding is only consulted for a VALUE-SEEKING goal, exactly like the
    empty-answer demotion it sits beside.
"""

from __future__ import annotations

import importlib

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")

GOAL = "Which PEP number is titled 'Adding Android as a supported platform'?"


def _history(answer: str, evidence_text: str) -> list[dict]:
    """One executed read whose output is `evidence_text`, then the done entry."""
    return [
        {
            "step": 1,
            "tool": "read_web_page",
            "action": "web_read",
            "status": "completed",
            "success": True,
            "output": {"content": evidence_text},
            "result": {"content": evidence_text},
        },
        {"step": 2, "tool": "done", "answer": answer},
    ]


def test_a_number_absent_from_the_evidence_is_not_grounded() -> None:
    """THE DEFECT, at the owner: '3.13' appears nowhere in what was read."""
    history = _history("3.13", "PEP 738 - Adding Android as a supported platform")

    assert orch_mod._answer_grounded_in_evidence("3.13", history, GOAL) is False


def test_the_number_the_run_actually_read_is_grounded() -> None:
    """THE BOUND THAT MATTERS MOST: the correct answer must still pass."""
    history = _history("738", "PEP 738 - Adding Android as a supported platform")

    assert orch_mod._answer_grounded_in_evidence("738", history, GOAL) is True


def test_the_loop_refuses_to_certify_an_ungrounded_value_answer() -> None:
    """The verdict, not the steer. `_grounding_bounce_reason` already catches
    this in-loop, but it only re-prompts -- a driver that repeats itself is
    accepted, and nothing re-checked it when the verdict was written."""
    history = _history("3.13", "PEP 738 - Adding Android as a supported platform")

    assert orch_mod._verified_answer_is_certifiable(GOAL, history) is False


def test_a_grounded_value_answer_is_still_certified() -> None:
    history = _history("738", "PEP 738 - Adding Android as a supported platform")

    assert orch_mod._verified_answer_is_certifiable(GOAL, history) is True


def test_an_action_goal_with_no_textual_answer_keeps_its_verdict() -> None:
    """THE BOUND already paid for once: the verifier recognises non-textual
    evidence (a click's post_action_evidence, a saved screenshot path), and
    gating those on text demoted genuinely browser-action-verified runs."""
    history = [
        {
            "step": 1, "tool": "click", "action": "click", "status": "completed",
            "success": True,
            "result": {"post_action_evidence": {"url_changed": True}},
        },
        {"step": 2, "tool": "done"},
    ]

    assert orch_mod._verified_answer_is_certifiable(
        "Proceed to checkout and submit the order", history
    ) is True


def test_an_empty_answer_is_left_to_the_existing_rule() -> None:
    """This must not duplicate or contradict the empty-answer demotion beside
    it -- an empty answer is not an UNGROUNDED one, and it already has an owner."""
    history = _history("", "PEP 738 - Adding Android as a supported platform")

    assert orch_mod._verified_answer_is_certifiable(GOAL, history) is True
