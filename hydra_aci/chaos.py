"""Deterministic chaos scenario classification for Hydra cohesion tests.

The helpers in this module do not inject failures into live websites. They
define Hydra's expected graceful-degradation posture for known failure classes
and prove the resulting state movement is legal according to the Kernel FSM.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, Mapping, Optional

from .kernel import VALID_TRANSITIONS
from .structured_logging import redact_secrets


@dataclass(frozen=True)
class ChaosScenario:
    """Expected graceful-degradation contract for a Hydra chaos case."""

    name: str
    head: str
    failure_class: str
    start_state: str
    next_state: str
    outcome: str
    fallback_reason: str
    recovery: str
    terminal: bool = False


CHAOS_SCENARIOS: Dict[str, ChaosScenario] = {
    "h1_timeout": ChaosScenario(
        name="h1_timeout",
        head="H1",
        failure_class="timeout",
        start_state="discovering",
        next_state="ingesting",
        outcome="degraded",
        fallback_reason="h1_timeout",
        recovery="continue_with_browser_probe",
    ),
    "h3_partial_capture": ChaosScenario(
        name="h3_partial_capture",
        head="H3",
        failure_class="partial_capture",
        start_state="ingesting",
        next_state="executing",
        outcome="degraded",
        fallback_reason="h3_partial_capture",
        recovery="execute_with_partial_structured_catalog",
    ),
    "h5_browser_crash_mid_probe": ChaosScenario(
        name="h5_browser_crash_mid_probe",
        head="H5",
        failure_class="browser_crash",
        start_state="executing",
        next_state="teardown",
        outcome="blocked",
        fallback_reason="h5_browser_crash",
        recovery="fail_closed_and_teardown",
        terminal=True,
    ),
    "h6_decrypt_failure": ChaosScenario(
        name="h6_decrypt_failure",
        head="H6",
        failure_class="decrypt_failure",
        start_state="executing",
        next_state="teardown",
        outcome="blocked",
        fallback_reason="h6_decrypt_failure",
        recovery="fail_closed_without_secret_exposure",
        terminal=True,
    ),
    "h7_false_positive_challenge": ChaosScenario(
        name="h7_false_positive_challenge",
        head="H7",
        failure_class="challenge_false_positive",
        start_state="executing",
        next_state="discovering",
        outcome="degraded",
        fallback_reason="challenge_false_positive",
        recovery="resume_by_rediscovering_current_page",
    ),
    "h8_storage_full": ChaosScenario(
        name="h8_storage_full",
        head="H8",
        failure_class="storage_full",
        start_state="executing",
        next_state="teardown",
        outcome="degraded",
        fallback_reason="h8_storage_full",
        recovery="return_result_without_archive_write",
        terminal=True,
    ),
    "partial_network_response": ChaosScenario(
        name="partial_network_response",
        head="H1",
        failure_class="partial_network_response",
        start_state="discovering",
        next_state="ingesting",
        outcome="degraded",
        fallback_reason="partial_network_response",
        recovery="continue_with_bounded_partial_evidence",
    ),
    "robots_changed_mid_session": ChaosScenario(
        name="robots_changed_mid_session",
        head="compliance",
        failure_class="robots_changed",
        start_state="executing",
        next_state="teardown",
        outcome="blocked",
        fallback_reason="robots_changed_mid_session",
        recovery="stop_external_activity_and_teardown",
        terminal=True,
    ),
}


def classify_chaos_event(
    scenario: str,
    *,
    current_state: str,
    error: Optional[BaseException] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify a known chaos scenario into a redaction-safe transition report.

    Args:
        scenario: Name from ``CHAOS_SCENARIOS``.
        current_state: Current Kernel FSM state.
        error: Optional exception object. Only the exception class name is
            returned; the message is measured but not echoed.
        metadata: Optional diagnostic metadata. Sensitive values are redacted.

    Returns:
        Redaction-safe report containing the fallback reason and expected next
        Kernel state.

    Raises:
        ValueError: If the scenario is unknown, the supplied start state is
            wrong, or the declared transition is not legal in the live Kernel
            FSM.
    """
    if scenario not in CHAOS_SCENARIOS:
        raise ValueError(f"Unknown chaos scenario: {scenario}")
    spec = CHAOS_SCENARIOS[scenario]
    current = _state_value(current_state)
    if current != spec.start_state:
        raise ValueError(
            f"{scenario} expected start state {spec.start_state!r}, got {current!r}"
        )
    allowed = VALID_TRANSITIONS.get(spec.start_state, set())
    if spec.next_state not in allowed:
        raise ValueError(
            f"{scenario} declares invalid Kernel transition "
            f"{spec.start_state}->{spec.next_state}"
        )

    report = asdict(spec)
    report.update(
        {
            "scenario": spec.name,
            "start_state": spec.start_state,
            "next_state": spec.next_state,
            "graceful_degradation": True,
            "redacted": True,
        }
    )
    if error is not None:
        report["error"] = {
            "class": error.__class__.__name__,
            "message_length": len(str(error)),
        }
    if metadata:
        report["metadata"] = redact_secrets(dict(metadata))
    return redact_secrets(report)


async def apply_chaos_transition(
    kernel: Any,
    session_id: str,
    scenario: str,
    *,
    error: Optional[BaseException] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify a chaos event and move the session through Kernel FSM.

    Args:
        kernel: ``OrchestrationKernel``-compatible object with ``sessions`` and
            async ``transition_state``.
        session_id: Existing Kernel session id.
        scenario: Name from ``CHAOS_SCENARIOS``.
        error: Optional exception object to summarize.
        metadata: Optional redaction-safe diagnostic metadata.

    Returns:
        The chaos classification report after the Kernel transition succeeds.

    Raises:
        ValueError: If the session is missing or the scenario is invalid.
    """
    sessions = getattr(kernel, "sessions", {})
    if session_id not in sessions:
        raise ValueError(f"Session {session_id!r} not found")
    current_state = sessions[session_id].get("state")
    report = classify_chaos_event(
        scenario,
        current_state=current_state,
        error=error,
        metadata=metadata,
    )
    await kernel.transition_state(session_id, report["next_state"])
    return report


def _state_value(state: Any) -> str:
    return str(getattr(state, "value", state))
