import pytest

from hydra_aci.runtime.fsm import (
    LifecycleEvent,
    LifecycleState,
    RuntimeStateMachine,
    TransitionError,
)


def test_runtime_fsm_follows_discovery_execution_and_close_path():
    fsm = RuntimeStateMachine()

    assert fsm.apply(LifecycleEvent.DISCOVER) is LifecycleState.DISCOVERING
    assert fsm.apply(LifecycleEvent.READY) is LifecycleState.READY
    assert fsm.apply(LifecycleEvent.EXECUTE) is LifecycleState.EXECUTING
    assert fsm.apply(LifecycleEvent.VERIFY) is LifecycleState.VERIFYING
    assert fsm.apply(LifecycleEvent.READY) is LifecycleState.READY
    assert fsm.apply(LifecycleEvent.CLOSE) is LifecycleState.CLOSING
    assert fsm.apply(LifecycleEvent.CLOSED) is LifecycleState.CLOSED


def test_runtime_fsm_rejects_illegal_transition_without_mutating_state():
    fsm = RuntimeStateMachine()

    with pytest.raises(TransitionError):
        fsm.apply(LifecycleEvent.EXECUTE)

    assert fsm.state is LifecycleState.CREATED


def test_runtime_state_inventory_matches_the_master_plan_exactly():
    assert {state.value for state in LifecycleState} == {
        "created",
        "discovering",
        "ready",
        "probing",
        "executing",
        "verifying",
        "challenge",
        "refreshing",
        "failed",
        "cancelled",
        "closing",
        "closed",
    }


def test_runtime_fsm_supports_probe_challenge_and_refresh_paths():
    fsm = RuntimeStateMachine()
    fsm.apply(LifecycleEvent.DISCOVER)
    fsm.apply(LifecycleEvent.READY)
    assert fsm.apply(LifecycleEvent.PROBE) is LifecycleState.PROBING
    assert fsm.apply(LifecycleEvent.CHALLENGE) is LifecycleState.CHALLENGE
    assert fsm.apply(LifecycleEvent.READY) is LifecycleState.READY
    assert fsm.apply(LifecycleEvent.REFRESH) is LifecycleState.REFRESHING
    assert fsm.apply(LifecycleEvent.READY) is LifecycleState.READY


@pytest.mark.parametrize("terminal_event", [LifecycleEvent.FAIL, LifecycleEvent.CANCEL])
def test_failure_and_cancellation_have_a_cleanup_path(terminal_event):
    fsm = RuntimeStateMachine()
    fsm.apply(LifecycleEvent.DISCOVER)

    state = fsm.apply(terminal_event)
    assert state in {LifecycleState.FAILED, LifecycleState.CANCELLED}
    assert fsm.apply(LifecycleEvent.CLOSE) is LifecycleState.CLOSING
    assert fsm.apply(LifecycleEvent.CLOSED) is LifecycleState.CLOSED


def test_failed_session_can_be_cancelled_before_cleanup():
    fsm = RuntimeStateMachine()
    fsm.apply(LifecycleEvent.FAIL)

    assert fsm.apply(LifecycleEvent.CANCEL) is LifecycleState.CANCELLED
