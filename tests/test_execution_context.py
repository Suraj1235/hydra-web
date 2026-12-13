import pytest

from hydra_aci.execution_context import HydraExecutionContext
from hydra_aci.runtime.fsm import LifecycleEvent


def test_execution_context_metadata_records_route_without_raw_goal():
    context = HydraExecutionContext(
        session_id="ctx-1",
        target="https://example.com",
        goal="fetch token sk-live-secret",
    )

    context.mark_head("H1", "api_surface_found", detail="openapi")
    context.select_route("api_call", reason="structured surface matched")
    context.mark_browser_launched(False)
    context.record_challenge_event(
        event="challenge_resolution",
        stage="pre_action",
        action="click",
        outcome="resolved",
        challenge_type="mfa",
        resolved=True,
        elapsed_ms=12,
    )
    context.transition("executing")
    context.mark_terminal(kernel_state="teardown", session_open=False)

    metadata = context.to_metadata()

    assert metadata["session_id"] == "ctx-1"
    assert metadata["state"] == "teardown"
    assert metadata["route_selected"] == "api_call"
    assert metadata["fallback_reason"] == "structured surface matched"
    assert metadata["browser_launched"] is False
    assert metadata["terminal"] is True
    assert metadata["kernel_state"] == "teardown"
    assert metadata["session_open"] is False
    assert metadata["head_checkpoints"]["H1"] == {
        "status": "api_surface_found",
        "detail": "openapi",
    }
    assert metadata["route_history"] == [
        {"route": "api_call", "reason": "structured surface matched"}
    ]
    assert metadata["challenge_events"] == [{
        "sequence": 1,
        "head": "H7",
        "event": "challenge_resolution",
        "stage": "pre_action",
        "action": "click",
        "outcome": "resolved",
        "challenge_type": "mfa",
        "resolved": True,
        "elapsed_ms": 12,
    }]
    assert "goal" not in metadata
    assert "sk-live-secret" not in repr(metadata)


def test_execution_context_carries_fingerprint_report_without_seed():
    context = HydraExecutionContext(
        session_id="ctx-2",
        target="https://example.com",
        goal="inspect",
    )
    report = {
        "head": "H5",
        "profile_id": "b" * 64,
        "seed_redacted": True,
        "coverage": {"canvas": True},
    }

    context.attach_fingerprint_report(report)
    report["profile_id"] = "mutated"

    metadata = context.to_metadata()

    assert metadata["fingerprint_report"]["profile_id"] == "b" * 64
    assert metadata["fingerprint_report"]["seed_redacted"] is True
    assert "seed" not in metadata["fingerprint_report"]
    assert "123456" not in repr(metadata)


def test_execution_context_emits_redaction_safe_phase_events():
    events = []
    context = HydraExecutionContext(
        session_id="ctx-3",
        target="https://example.com?token=secret-target",
        goal="use password super-secret",
        event_callback=events.append,
    )

    context.transition("scout")
    context.mark_head("H1", "api_surface_found", detail="openapi")
    context.select_route("api_call", reason="structured surface matched")
    context.mark_browser_launched(False)
    context.mark_terminal(kernel_state="teardown", session_open=False)

    assert [event["type"] for event in events] == [
        "state",
        "head",
        "route",
        "browser",
        "terminal",
    ]
    assert events[0] == {
        "sequence": 1,
        "type": "state",
        "session_id": "ctx-3",
        "state": "scout",
    }
    assert events[1]["head"] == "H1"
    assert events[1]["status"] == "api_surface_found"
    assert events[2]["route"] == "api_call"
    assert events[3]["browser_launched"] is False
    assert events[4]["terminal"] is True
    wire = repr(events)
    assert "super-secret" not in wire
    assert "secret-target" not in wire


def test_execution_context_emits_typed_kernel_events_separately_from_phases():
    kernel_events = []
    context = HydraExecutionContext(
        session_id="ctx-4",
        target="https://example.com",
        goal="inspect",
        kernel_event_callback=kernel_events.append,
    )

    context.transition("scout")
    context.transition(LifecycleEvent.DISCOVER)

    assert kernel_events == [LifecycleEvent.DISCOVER]
    assert context.state == "scout"
    with pytest.raises(AttributeError):
        context.state = "executing"


def test_execution_context_rejects_internal_cleanup_events():
    context = HydraExecutionContext(
        session_id="ctx-cleanup",
        target="https://example.com",
        goal="inspect",
    )

    for event in (LifecycleEvent.CLOSE, LifecycleEvent.CLOSED):
        with pytest.raises(ValueError, match="internal|close"):
            context.emit_kernel_event(event)


def test_execution_context_histories_and_payloads_are_bounded():
    context = HydraExecutionContext(
        session_id="ctx-bounded",
        target="https://example.com",
        goal="inspect",
    )

    for index in range(300):
        context.select_route(f"route-{index}")
        context.record_challenge_event(
            event="challenge",
            stage="pre_action",
            action="click",
            outcome="resolved",
        )

    metadata = context.to_metadata()
    assert len(metadata["route_history"]) == 256
    assert len(metadata["challenge_events"]) == 256
    assert metadata["route_history"][0]["route"] == "route-44"
    assert metadata["challenge_events"][0]["sequence"] == 45

    with pytest.raises(ValueError, match="payload"):
        context.record_challenge_event(
            event="challenge",
            stage="pre_action",
            action="click",
            outcome="blocked",
            detail="x" * (128 * 1024),
        )
