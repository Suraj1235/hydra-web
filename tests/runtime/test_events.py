from hydra_aci.runtime.events import EventHistory, RuntimeEventType, freeze
from hydra_aci.runtime.fsm import LifecycleState
import pytest


def test_event_history_is_monotonic_and_bounded():
    history = EventHistory(max_events=2)
    first = history.record(RuntimeEventType.STATE_CHANGED, LifecycleState.CREATED, {"n": 1})
    second = history.record(RuntimeEventType.STATE_CHANGED, LifecycleState.DISCOVERING, {"n": 2})
    third = history.record(RuntimeEventType.STATE_CHANGED, LifecycleState.READY, {"n": 3})

    assert (first.sequence, second.sequence, third.sequence) == (1, 2, 3)
    assert [event.sequence for event in history.snapshot()] == [2, 3]
    assert history.version == 3


def test_event_payload_is_copied_from_caller():
    history = EventHistory(max_events=2)
    payload = {"nested": {"value": "public"}}
    history.record(RuntimeEventType.STATE_CHANGED, LifecycleState.CREATED, payload)
    payload["nested"]["value"] = "changed"

    assert history.snapshot()[0].data["nested"]["value"] == "public"

    with pytest.raises(TypeError):
        history.snapshot()[0].data["nested"]["value"] = "mutated"


def test_event_history_enforces_its_total_event_budget():
    history = EventHistory(max_events=2, max_total_events=2)
    history.record(RuntimeEventType.STATE_CHANGED, LifecycleState.CREATED, {})
    history.record(RuntimeEventType.STATE_CHANGED, LifecycleState.DISCOVERING, {})

    with pytest.raises(RuntimeError, match="event budget"):
        history.record(RuntimeEventType.STATE_CHANGED, LifecycleState.READY, {})


@pytest.mark.parametrize("value", [object(), {"items": {1, 2}}, {"fn": lambda: None}])
def test_freeze_rejects_values_that_are_not_json_serializable(value):
    with pytest.raises((TypeError, ValueError), match="JSON"):
        freeze(value)


def test_invalid_or_oversized_event_payload_does_not_advance_history():
    history = EventHistory(max_events=2)

    with pytest.raises((TypeError, ValueError), match="JSON|payload"):
        history.record(
            RuntimeEventType.TELEMETRY,
            LifecycleState.CREATED,
            {"payload": "x" * (128 * 1024)},
        )

    assert history.version == 0
    assert history.snapshot() == ()
