"""Typed finite-state machine for the Hydra session lifecycle."""

from __future__ import annotations

from enum import Enum
from types import MappingProxyType
from typing import Mapping


class LifecycleState(str, Enum):
    CREATED = "created"
    DISCOVERING = "discovering"
    READY = "ready"
    PROBING = "probing"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    CHALLENGE = "challenge"
    REFRESHING = "refreshing"
    FAILED = "failed"
    CANCELLED = "cancelled"
    CLOSING = "closing"
    CLOSED = "closed"


class LifecycleEvent(str, Enum):
    DISCOVER = "discover"
    READY = "ready"
    PROBE = "probe"
    EXECUTE = "execute"
    VERIFY = "verify"
    CHALLENGE = "challenge"
    REFRESH = "refresh"
    FAIL = "fail"
    CANCEL = "cancel"
    CLOSE = "close"
    CLOSED = "closed"


class TransitionError(ValueError):
    """Raised when an event is not valid from the current lifecycle state."""


_BASE_TRANSITIONS: dict[LifecycleState, dict[LifecycleEvent, LifecycleState]] = {
    LifecycleState.CREATED: {
        LifecycleEvent.DISCOVER: LifecycleState.DISCOVERING,
        LifecycleEvent.FAIL: LifecycleState.FAILED,
        LifecycleEvent.CANCEL: LifecycleState.CANCELLED,
        LifecycleEvent.CLOSE: LifecycleState.CLOSING,
    },
    LifecycleState.DISCOVERING: {
        LifecycleEvent.READY: LifecycleState.READY,
        LifecycleEvent.PROBE: LifecycleState.PROBING,
        LifecycleEvent.CHALLENGE: LifecycleState.CHALLENGE,
        LifecycleEvent.FAIL: LifecycleState.FAILED,
        LifecycleEvent.CANCEL: LifecycleState.CANCELLED,
        LifecycleEvent.CLOSE: LifecycleState.CLOSING,
    },
    LifecycleState.READY: {
        LifecycleEvent.DISCOVER: LifecycleState.DISCOVERING,
        LifecycleEvent.PROBE: LifecycleState.PROBING,
        LifecycleEvent.EXECUTE: LifecycleState.EXECUTING,
        LifecycleEvent.CHALLENGE: LifecycleState.CHALLENGE,
        LifecycleEvent.REFRESH: LifecycleState.REFRESHING,
        LifecycleEvent.FAIL: LifecycleState.FAILED,
        LifecycleEvent.CANCEL: LifecycleState.CANCELLED,
        LifecycleEvent.CLOSE: LifecycleState.CLOSING,
    },
    LifecycleState.PROBING: {
        LifecycleEvent.READY: LifecycleState.READY,
        LifecycleEvent.EXECUTE: LifecycleState.EXECUTING,
        LifecycleEvent.VERIFY: LifecycleState.VERIFYING,
        LifecycleEvent.CHALLENGE: LifecycleState.CHALLENGE,
        LifecycleEvent.REFRESH: LifecycleState.REFRESHING,
        LifecycleEvent.FAIL: LifecycleState.FAILED,
        LifecycleEvent.CANCEL: LifecycleState.CANCELLED,
        LifecycleEvent.CLOSE: LifecycleState.CLOSING,
    },
    LifecycleState.EXECUTING: {
        LifecycleEvent.DISCOVER: LifecycleState.DISCOVERING,
        LifecycleEvent.READY: LifecycleState.READY,
        LifecycleEvent.VERIFY: LifecycleState.VERIFYING,
        LifecycleEvent.CHALLENGE: LifecycleState.CHALLENGE,
        LifecycleEvent.FAIL: LifecycleState.FAILED,
        LifecycleEvent.CANCEL: LifecycleState.CANCELLED,
        LifecycleEvent.CLOSE: LifecycleState.CLOSING,
    },
    LifecycleState.VERIFYING: {
        LifecycleEvent.READY: LifecycleState.READY,
        LifecycleEvent.EXECUTE: LifecycleState.EXECUTING,
        LifecycleEvent.CHALLENGE: LifecycleState.CHALLENGE,
        LifecycleEvent.FAIL: LifecycleState.FAILED,
        LifecycleEvent.CANCEL: LifecycleState.CANCELLED,
        LifecycleEvent.CLOSE: LifecycleState.CLOSING,
    },
    LifecycleState.CHALLENGE: {
        LifecycleEvent.READY: LifecycleState.READY,
        LifecycleEvent.PROBE: LifecycleState.PROBING,
        LifecycleEvent.EXECUTE: LifecycleState.EXECUTING,
        LifecycleEvent.FAIL: LifecycleState.FAILED,
        LifecycleEvent.CANCEL: LifecycleState.CANCELLED,
        LifecycleEvent.CLOSE: LifecycleState.CLOSING,
    },
    LifecycleState.REFRESHING: {
        LifecycleEvent.READY: LifecycleState.READY,
        LifecycleEvent.PROBE: LifecycleState.PROBING,
        LifecycleEvent.FAIL: LifecycleState.FAILED,
        LifecycleEvent.CANCEL: LifecycleState.CANCELLED,
        LifecycleEvent.CLOSE: LifecycleState.CLOSING,
    },
    LifecycleState.FAILED: {
        LifecycleEvent.CANCEL: LifecycleState.CANCELLED,
        LifecycleEvent.CLOSE: LifecycleState.CLOSING,
    },
    LifecycleState.CANCELLED: {LifecycleEvent.CLOSE: LifecycleState.CLOSING},
    LifecycleState.CLOSING: {LifecycleEvent.CLOSED: LifecycleState.CLOSED},
    LifecycleState.CLOSED: {},
}

TRANSITIONS: Mapping[LifecycleState, Mapping[LifecycleEvent, LifecycleState]] = (
    MappingProxyType(
        {state: MappingProxyType(dict(edges)) for state, edges in _BASE_TRANSITIONS.items()}
    )
)


class RuntimeStateMachine:
    """Small deterministic state machine with guarded, atomic transitions."""

    def __init__(self, state: LifecycleState = LifecycleState.CREATED) -> None:
        self._state = state

    @property
    def state(self) -> LifecycleState:
        return self._state

    def apply(self, event: LifecycleEvent) -> LifecycleState:
        if not isinstance(event, LifecycleEvent):
            raise TypeError("runtime transitions require LifecycleEvent")
        try:
            new_state = TRANSITIONS[self._state][event]
        except KeyError as exc:
            raise TransitionError(
                f"event {event.value!r} is invalid from state {self._state.value!r}"
            ) from exc
        self._state = new_state
        return new_state
