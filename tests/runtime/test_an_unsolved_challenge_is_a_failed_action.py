"""An unsolved challenge fails the ACTION; it does not pause the RUN for a human.

MEASURED live 2026-08-14 at 50eb555, board class C10 (cheapest JFK->LAX fare)::

    tool: navigate -> https://www.skyscanner.com/transport/flights/jfk/lax/260904/?...
    status: pending_human
    error: {'code': 'mfa_required',
            'message': "Challenge blocked action 'navigate' at post_action: image_to_text",
            'retryable': False}

The run ended at 2 steps, every step successful, holding a correct flight URL,
waiting for a human to read a distorted image. Consequence 1 says no human is
coming, and every solver in `head7_router` is a PAID service needing an api_key,
so unattended there is no path through the challenge at all.

WHERE IT HAPPENS. `action_executor.execute()` runs an H7 checkpoint at
`post_action` ONLY when the action already succeeded (`result.get("success")`),
then discards that success into `_pending_mfa`. So a navigate that WORKED became
a pause. The pre_action checkpoint is the same wall one step earlier.

WHY A FAILED ACTION IS THE RIGHT SHAPE. The driver already knows how to react to
a failed action with an actionable error -- `_type` returns exactly that when a
field rejects a write ("try a different field/selector, or interact with the
control that reveals it first") and the loop routes around it. A pause has no
such affordance: nothing consumes it unattended.

WHAT MUST NOT CHANGE. `PendingKind.FINANCIAL_CONFIRMATION` and
`DESTRUCTIVE_CONFIRMATION` are DELIBERATE holds before an irreversible act and
must keep pausing -- C24's negative control depends on the run stopping at a
checkout finalize rather than walking past it. Those come from the side-effect
gate, not from `_run_h7_checkpoint`, and this change does not touch them.

ATTEMPT 2. Attempt 1 wired the same idea at the DESTINATION loop and made C10
worse (2-3 steps -> 0): discarding a whole route throws away the work it had
already done. The action is the right seam.
"""

from __future__ import annotations

import pytest

from hydra_aci.action_executor import _challenge_block_result


class TestTheChallengeFailsTheAction:
    def test_it_is_not_a_human_pause(self) -> None:
        out = _challenge_block_result(
            "navigate", "Challenge blocked action 'navigate' at post_action: image_to_text"
        )
        assert out.get("status") != "pending_human", (
            "an unsolved challenge still pauses for a human who never comes"
        )
        assert "pending_action" not in out

    def test_it_reports_failure(self) -> None:
        out = _challenge_block_result("navigate", "Challenge blocked at post_action: image_to_text")
        assert out["success"] is False

    def test_it_is_retryable_so_the_driver_may_route_around(self) -> None:
        # `retryable: False` was the third rule broken -- it told the loop not to
        # bother trying anything else, on a goal that PASSED at 7bac5fa from a
        # source that does not challenge.
        assert out_retryable(_challenge_block_result("navigate", "Challenge blocked")) is True

    def test_the_error_names_the_challenge_so_the_driver_can_act(self) -> None:
        out = _challenge_block_result(
            "navigate", "Challenge blocked action 'navigate' at post_action: image_to_text"
        )
        blob = str(out)
        assert "image_to_text" in blob
        assert "challenge" in blob.lower()

    def test_it_tells_the_driver_to_try_another_source(self) -> None:
        # The affordance is the whole point: a failed action the driver cannot
        # act on is no better than a pause.
        out = _challenge_block_result("navigate", "Challenge blocked")
        assert "another" in str(out).lower() or "different" in str(out).lower()

    @pytest.mark.parametrize("action", ["navigate", "click", "type", "extract_content"])
    def test_every_browser_action_gets_the_same_shape(self, action: str) -> None:
        out = _challenge_block_result(action, "Challenge blocked")
        assert out["success"] is False and out.get("status") != "pending_human"


def out_retryable(out: dict) -> bool:
    err = out.get("error")
    if isinstance(err, dict):
        return bool(err.get("retryable"))
    return False
