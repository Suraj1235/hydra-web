from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Union

from .audit.redaction import redact_sensitive
from .runtime.events import MAX_EVENT_PAYLOAD_BYTES, json_payload_size, json_safe_copy
from .runtime.fsm import LifecycleEvent

_MAX_CONTEXT_HISTORY = 256


def _bounded_payload(value: Any) -> Any:
    copied = json_safe_copy(value)
    safe = json_safe_copy(redact_sensitive(copied))
    if json_payload_size(safe) > MAX_EVENT_PAYLOAD_BYTES:
        raise ValueError(
            f"execution context payload exceeds {MAX_EVENT_PAYLOAD_BYTES} byte limit"
        )
    return safe


@dataclass
class HydraExecutionContext:
    session_id: str
    target: str
    goal: str
    route_selected: Optional[str] = None
    fallback_reason: Optional[str] = None
    browser_launched: bool = False
    head_status: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    route_history: List[Dict[str, str]] = field(default_factory=list)
    challenge_events: List[Dict[str, Any]] = field(default_factory=list)
    fingerprint_report: Optional[Dict[str, Any]] = None
    terminal: bool = False
    kernel_state: Optional[str] = None
    session_open: Optional[bool] = None
    event_callback: Optional[Callable[[Dict[str, Any]], None]] = field(
        default=None,
        repr=False,
        compare=False,
    )
    kernel_event_callback: Optional[Callable[[LifecycleEvent], None]] = field(
        default=None,
        repr=False,
        compare=False,
    )
    _event_sequence: int = field(default=0, init=False, repr=False, compare=False)
    _challenge_sequence: int = field(default=0, init=False, repr=False, compare=False)
    _phase: str = field(default="init", init=False, repr=False, compare=False)

    @property
    def state(self) -> str:
        """Legacy read-only projection of phase or terminal kernel state."""

        if self.terminal:
            return self.kernel_state or "teardown"
        return self._phase

    def mark_head(self, head: str, status: str, detail: Optional[str] = None) -> None:
        checkpoint: Dict[str, Any] = {"status": status}
        if detail:
            checkpoint["detail"] = detail
        head_name = str(head)
        staged = _bounded_payload({"head": head_name, "checkpoint": checkpoint})
        safe_checkpoint = staged["checkpoint"]
        if head_name not in self.head_status and len(self.head_status) >= 256:
            del self.head_status[next(iter(self.head_status))]
        self.head_status[head_name] = safe_checkpoint
        self._emit_event({
            "type": "head",
            "head": str(head),
            "status": str(status),
        })

    def select_route(self, route: str, reason: Optional[str] = None) -> None:
        entry = {"route": route}
        if reason:
            entry["reason"] = reason
        safe_entry = _bounded_payload(entry)
        self.route_selected = str(route)
        self.fallback_reason = str(reason) if reason is not None else None
        self.route_history.append(safe_entry)
        del self.route_history[:-_MAX_CONTEXT_HISTORY]
        event = {
            "type": "route",
            "route": str(route),
        }
        if reason:
            event["reason"] = str(reason)
        self._emit_event(event)

    def mark_browser_launched(self, launched: bool = True) -> None:
        self.browser_launched = launched
        self._emit_event({
            "type": "browser",
            "browser_launched": bool(launched),
        })

    def attach_fingerprint_report(self, report: Optional[Dict[str, Any]]) -> None:
        self.fingerprint_report = _bounded_payload(report) if isinstance(report, dict) else None

    def record_challenge_event(
        self,
        event: str,
        stage: str,
        action: str,
        outcome: str,
        challenge_type: Optional[str] = None,
        **details: Any,
    ) -> None:
        sequence = self._challenge_sequence + 1
        entry: Dict[str, Any] = {
            "sequence": sequence,
            "head": "H7",
            "event": event,
            "stage": stage,
            "action": action,
            "outcome": outcome,
        }
        if challenge_type:
            entry["challenge_type"] = challenge_type
        for key, value in details.items():
            if value is not None:
                entry[key] = value
        safe_entry = _bounded_payload(entry)
        self._challenge_sequence = sequence
        self.challenge_events.append(safe_entry)
        del self.challenge_events[:-_MAX_CONTEXT_HISTORY]
        event_entry: Dict[str, Any] = {
            "type": "challenge",
            "head": "H7",
            "event": str(event),
            "stage": str(stage),
            "action": str(action),
            "outcome": str(outcome),
        }
        if challenge_type:
            event_entry["challenge_type"] = str(challenge_type)
        self._emit_event(event_entry)

    def transition(self, state: Union[str, LifecycleEvent]) -> None:
        if isinstance(state, LifecycleEvent):
            self.emit_kernel_event(state)
            return
        next_state = str(state)
        self._phase = next_state
        self._emit_event({
            "type": "state",
            "state": next_state,
        })

    def emit_kernel_event(self, event: LifecycleEvent) -> None:
        """Forward a typed lifecycle request without becoming a state authority."""

        if not isinstance(event, LifecycleEvent):
            raise TypeError("kernel lifecycle events must be LifecycleEvent values")
        if event in {LifecycleEvent.CLOSE, LifecycleEvent.CLOSED}:
            raise ValueError("cleanup events are internal; use runtime close()")
        if self.kernel_event_callback is None:
            return
        try:
            self.kernel_event_callback(event)
        except Exception:
            return

    def mark_terminal(
        self,
        kernel_state: Optional[Any] = None,
        session_open: bool = False,
    ) -> None:
        self.terminal = True
        self.session_open = bool(session_open)
        if kernel_state is not None:
            self.kernel_state = getattr(kernel_state, "value", str(kernel_state))
        else:
            self.kernel_state = None
        self._emit_event({
            "type": "terminal",
            "terminal": True,
            "kernel_state": self.kernel_state,
            "session_open": self.session_open,
        })

    def to_metadata(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "state": self.state,
            "route_selected": self.route_selected,
            "fallback_reason": self.fallback_reason,
            "browser_launched": self.browser_launched,
            "terminal": self.terminal,
            "kernel_state": self.kernel_state,
            "session_open": self.session_open,
            "head_checkpoints": deepcopy(self.head_status),
            "route_history": deepcopy(self.route_history),
            "challenge_events": deepcopy(self.challenge_events),
            "fingerprint_report": deepcopy(self.fingerprint_report),
        }

    def _emit_event(self, event: Dict[str, Any]) -> None:
        if self.event_callback is None:
            return
        sequence = self._event_sequence + 1
        payload = _bounded_payload({
            "sequence": sequence,
            "session_id": self.session_id,
            **event,
        })
        self._event_sequence = sequence
        try:
            self.event_callback(deepcopy(payload))
        except Exception:
            return
