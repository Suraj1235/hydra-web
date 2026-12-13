import pytest

from hydra_aci.chaos import CHAOS_SCENARIOS, apply_chaos_transition, classify_chaos_event
from hydra_aci.kernel import OrchestrationKernel, SessionState, VALID_TRANSITIONS


CANARY = "HYDRA_CHAOS_CANARY_SECRET"


@pytest.mark.parametrize(
    ("scenario", "start_state", "next_state", "fallback_reason", "terminal"),
    [
        ("h1_timeout", "discovering", "ingesting", "h1_timeout", False),
        ("h3_partial_capture", "ingesting", "executing", "h3_partial_capture", False),
        ("h5_browser_crash_mid_probe", "executing", "teardown", "h5_browser_crash", True),
        ("h6_decrypt_failure", "executing", "teardown", "h6_decrypt_failure", True),
        ("h7_false_positive_challenge", "executing", "discovering", "challenge_false_positive", False),
        ("h8_storage_full", "executing", "teardown", "h8_storage_full", True),
        ("partial_network_response", "discovering", "ingesting", "partial_network_response", False),
        ("robots_changed_mid_session", "executing", "teardown", "robots_changed_mid_session", True),
    ],
)
def test_chaos_scenarios_degrade_with_valid_kernel_transition(
    scenario,
    start_state,
    next_state,
    fallback_reason,
    terminal,
):
    report = classify_chaos_event(
        scenario,
        current_state=start_state,
        error=RuntimeError(f"simulated failure {CANARY}"),
    )

    assert report["scenario"] == scenario
    assert report["start_state"] == start_state
    assert report["next_state"] == next_state
    assert report["fallback_reason"] == fallback_reason
    assert report["terminal"] is terminal
    assert report["graceful_degradation"] is True
    assert report["redacted"] is True
    assert next_state in VALID_TRANSITIONS[start_state]
    assert CANARY not in str(report)


@pytest.mark.asyncio
async def test_apply_chaos_transition_uses_kernel_fsm_owner():
    kernel = OrchestrationKernel()
    session_id = "chaos-session"
    kernel.sessions[session_id] = {"state": SessionState.DISCOVERING, "history": []}

    report = await apply_chaos_transition(kernel, session_id, "h1_timeout")

    assert report["outcome"] == "degraded"
    assert report["start_state"] == "discovering"
    assert report["next_state"] == "ingesting"
    assert kernel.sessions[session_id]["state"] == "ingesting"
    assert kernel.sessions[session_id]["history"][-1]["data"]["event"] == "state_transition"


def test_chaos_classifier_rejects_wrong_start_state():
    with pytest.raises(ValueError, match="expected start state"):
        classify_chaos_event("h1_timeout", current_state="executing")


def test_chaos_classifier_rejects_unknown_scenario():
    with pytest.raises(ValueError, match="Unknown chaos scenario"):
        classify_chaos_event("surprise_failure", current_state="discovering")


def test_chaos_scenario_registry_covers_s7g_list():
    assert set(CHAOS_SCENARIOS) == {
        "h1_timeout",
        "h3_partial_capture",
        "h5_browser_crash_mid_probe",
        "h6_decrypt_failure",
        "h7_false_positive_challenge",
        "h8_storage_full",
        "partial_network_response",
        "robots_changed_mid_session",
    }
