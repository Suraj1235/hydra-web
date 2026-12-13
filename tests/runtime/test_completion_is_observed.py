"""No run reports completion without carrying the final page's content.

COUNCIL RULING (1 fable + 2 opus, 2026-08-15). All three seats independently
rejected the framing this started with.

THE DEFECT, measured twice:

    benchmark T4   3 fields typed, submit=yes, submission_marker=no, status=completed
                   FAIL at 59.4s under a 120s cap -- not a timeout.
                   browser-use does the readback unprompted: 3 steps, 22.7s, PASS.
    board C17c     clicks Save in 4 steps, never reloads to read back.

Hydra performs the mutating action and declares the goal complete without ever
observing what it produced.

WHY THIS IS NOT A SIDE-EFFECT-CLASSIFICATION PROBLEM. Classification answers
"MAY I do this" -- it is a pre-action safety axis whose failure mode is a missed
gate, and it deliberately fails OPEN (UNKNOWN auto-executes). Verification
answers "DID IT HAPPEN" -- a post-action competence question whose failure mode
is false success. Routing the second through the first makes the honesty of a
run's evidence depend on a classifier designed to be wrong-but-safe. You do not
need to know an action was mutating in order to look at what it produced, so the
capture is UNCONDITIONAL -- exactly as the two existing call sites already are.

THE THREE REJECTED DESIGNS, each with the cost that killed it:

  A. classify click/type as MUTATING
     -> `_MUTATION_REPLAY_GUARD_EFFECTS` then refuses a second identical
        (tool, args): every "Next", "Load more", and the C17a radio re-click.
     -> AND `planner.py:268` uses `-_SIDE_EFFECT_SAFETY[side_effect]` as a SORT
        KEY (UNKNOWN=0, MUTATING=2), silently reordering every plan on the board.
  B. a new PAGE_STATE_CHANGE tier
     -> an 8th membership list; `planner.py:268` and `target_resolver.py` index
        the safety dict DIRECTLY, so a missing key is a KeyError at plan time.
  C. project the action onto the history entry
     -> unnecessary: the action is ALREADY reachable (`trace[0]["action"]`,
        stamped by the executor; `llm_policy._entry_action` already reads it) --
        and unconditional capture needs no action at all.

THE SEAM. `_capture_completion_evidence` already exists and already states this
invariant in its own docstring. It is called from the verifier-backed exits
(`interaction_goal_completion_proven`) and from the budget-end-with-proof exit --
but NOT from the policy-done exit, which is the one a form-fill run actually
takes, because ordered-clause completion is rarely satisfied by a driver that
types, clicks, and says done.

PLACEMENT IS LOAD-BEARING. The capture goes BEFORE `_grounding_bounce_reason`,
not immediately before `policy_completed = True`. Placed after the bounce check,
the evidence would arrive too late to GRADE the answer and would merely decorate
it -- the same shape as the already-ruled "verifier passes on a goal
restatement" defect. Placed before, an ungrounded "Submitted successfully." can
still be refused.
"""

from __future__ import annotations

import inspect

from hydra_aci.runtime.orchestrator import HydraOrchestrator


class TestThePolicyDoneExitObserves:
    def test_the_capture_is_wired_to_three_exits(self) -> None:
        src = inspect.getsource(HydraOrchestrator._agent_loop)
        assert src.count("_capture_completion_evidence") >= 3, (
            "the policy-done exit still leaves the loop without observing what "
            "the final action produced"
        )

    def test_it_captures_before_the_answer_is_graded(self) -> None:
        """The ruling's load-bearing half: evidence must GRADE, not decorate.

        Compares STATEMENTS, not raw substrings: the explanatory comment beside
        the call names `_grounding_bounce_reason` too, and a naive
        `src.index()` finds the comment first.
        """
        lines = inspect.getsource(HydraOrchestrator._agent_loop).splitlines()

        def _first_statement(needle: str) -> int:
            for index, line in enumerate(lines):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if needle in stripped:
                    return index
            raise AssertionError(f"{needle} is not called in the agent loop")

        capture = _first_statement("self._capture_completion_evidence(")
        bounce = _first_statement("_grounding_bounce_reason(")
        assert capture < bounce, (
            "the completion capture runs AFTER the grounding check, so the "
            "evidence cannot refuse a fabricated answer -- it only decorates it"
        )


class TestTheTaxonomyIsUntouched:
    """Rulings 1 and 2: this is not a classification problem, and the safety
    axis must not move to express an observation need."""

    def test_clicks_are_not_reclassified(self) -> None:
        from hydra_aci.side_effects import SideEffect, classify_tool_operation

        effect = classify_tool_operation(
            {"action": "click", "target_name": "Send", "role": "button"}
        )
        assert effect is SideEffect.UNKNOWN, (
            "a click was reclassified; that arms the mutation-replay guard "
            "against repeated Next/Load-more clicks and reorders every plan"
        )

    def test_the_replay_guard_set_is_unchanged(self) -> None:
        from hydra_aci.runtime.orchestrator import _MUTATION_REPLAY_GUARD_EFFECTS

        assert _MUTATION_REPLAY_GUARD_EFFECTS == {"mutating", "destructive", "financial"}

    def test_no_new_side_effect_member_was_added(self) -> None:
        from hydra_aci.side_effects import SideEffect

        assert {member.value for member in SideEffect} == {
            "read_only",
            "idempotent_write",
            "mutating",
            "destructive",
            "financial",
            "authentication",
            "unknown",
        }


class TestTheCaptureStaysBounded:
    """It must remain the cheap, deterministic, never-fatal read it already is."""

    def test_it_is_not_an_llm_turn(self) -> None:
        src = inspect.getsource(HydraOrchestrator._capture_completion_evidence)
        for forbidden in ("async_call_llm", "call_llm", "policy("):
            assert forbidden not in src

    def test_it_reads_the_open_page_rather_than_navigating(self) -> None:
        # A re-navigate would re-POST the form it just submitted.
        src = inspect.getsource(HydraOrchestrator._capture_completion_evidence)
        assert "_extract_content" in src
        assert "goto" not in src

    def test_it_never_raises(self) -> None:
        src = inspect.getsource(HydraOrchestrator._capture_completion_evidence)
        assert "except Exception" in src
