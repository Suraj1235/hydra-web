"""Immutable, monotonic, bounded runtime event history."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
import math
from types import MappingProxyType
from typing import Any, Mapping

from ..audit.redaction import redact_sensitive
from .fsm import LifecycleState

MAX_EVENT_PAYLOAD_BYTES = 64 * 1024
_MAX_JSON_DEPTH = 64


def json_safe_copy(value: Any) -> Any:
    """Copy a value while enforcing the runtime's strict JSON data contract."""

    active: set[int] = set()

    def visit(item: Any, depth: int) -> Any:
        if depth > _MAX_JSON_DEPTH:
            raise ValueError("JSON value exceeds maximum nesting depth")
        if item is None or isinstance(item, bool):
            return item
        if isinstance(item, str):
            if isinstance(item, Enum):
                return str(item.value)
            return str(item)
        if isinstance(item, int):
            return int(item)
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError("JSON numbers must be finite")
            return float(item)
        if isinstance(item, Mapping):
            identity = id(item)
            if identity in active:
                raise ValueError("JSON values cannot contain cycles")
            active.add(identity)
            try:
                copied: dict[str, Any] = {}
                for key, child in item.items():
                    if not isinstance(key, str):
                        raise TypeError("JSON object keys must be strings")
                    copied[str(key)] = visit(child, depth + 1)
                return copied
            finally:
                active.remove(identity)
        if isinstance(item, (list, tuple)):
            identity = id(item)
            if identity in active:
                raise ValueError("JSON values cannot contain cycles")
            active.add(identity)
            try:
                return [visit(child, depth + 1) for child in item]
            finally:
                active.remove(identity)
        raise TypeError(f"value of type {type(item).__name__} is not JSON serializable")

    return visit(value, 0)


def json_payload_size(value: Any) -> int:
    """Return the UTF-8 JSON size after validating and copying the value."""

    copied = json_safe_copy(value)
    encoded = json.dumps(
        copied,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return len(encoded)


def freeze(value: Any) -> Any:
    """Return an immutable copy of a strict JSON value."""

    def immutable(item: Any) -> Any:
        if isinstance(item, dict):
            return MappingProxyType({key: immutable(child) for key, child in item.items()})
        if isinstance(item, list):
            return tuple(immutable(child) for child in item)
        return item

    return immutable(json_safe_copy(value))


def freeze_redacted(
    value: Any,
    *,
    max_payload_bytes: int | None = None,
) -> tuple[Any, int]:
    """Validate, redact, size, and freeze a runtime payload without side effects."""

    copied = json_safe_copy(value)
    redacted = json_safe_copy(redact_sensitive(copied))
    size = json_payload_size(redacted)
    if max_payload_bytes is not None and size > max_payload_bytes:
        raise ValueError(
            f"runtime payload exceeds {max_payload_bytes} byte limit"
        )
    return freeze(redacted), size


class RuntimeEventType(str, Enum):
    STATE_CHANGED = "state_changed"
    TELEMETRY = "telemetry"
    CATALOG_CHANGED = "catalog_changed"
    ROUTE_CHANGED = "route_changed"
    FAILURE = "failure"
    LEASE_RELEASED = "lease_released"
    #: Task 3A: hydra_aci.runtime.assets.AssetManager install-progress
    #: events (download started/verifying/verified/rolled-back), emitted
    #: instead of blocking on a user prompt.
    ASSET_INSTALL = "asset_install"


@dataclass(frozen=True)
class RuntimeEvent:
    sequence: int
    event_type: RuntimeEventType
    state: LifecycleState
    data: Mapping[str, Any]
    timestamp: datetime


class EventHistory:
    def __init__(
        self,
        max_events: int = 256,
        max_total_events: int | None = None,
        max_payload_bytes: int = MAX_EVENT_PAYLOAD_BYTES,
    ) -> None:
        if max_events < 1:
            raise ValueError("max_events must be positive")
        if max_total_events is not None and max_total_events < 0:
            raise ValueError("max_total_events must be non-negative")
        if max_payload_bytes < 1:
            raise ValueError("max_payload_bytes must be positive")
        self._events: deque[RuntimeEvent] = deque(maxlen=max_events)
        self._max_total_events = max_total_events
        self._max_payload_bytes = max_payload_bytes
        self._version = 0

    @property
    def version(self) -> int:
        return self._version

    def record(
        self,
        event_type: RuntimeEventType,
        state: LifecycleState,
        data: Mapping[str, Any],
    ) -> RuntimeEvent:
        if self._max_total_events is not None and self._version >= self._max_total_events:
            raise RuntimeError("event budget exceeded")
        if not isinstance(data, Mapping):
            raise TypeError("runtime event data must be a JSON object")
        frozen_data, _ = freeze_redacted(
            data,
            max_payload_bytes=self._max_payload_bytes,
        )
        sequence = self._version + 1
        event = RuntimeEvent(
            sequence=sequence,
            event_type=event_type,
            state=state,
            data=frozen_data,
            timestamp=datetime.now(timezone.utc),
        )
        self._events.append(event)
        self._version = sequence
        return event

    def snapshot(self) -> tuple[RuntimeEvent, ...]:
        return tuple(self._events)
