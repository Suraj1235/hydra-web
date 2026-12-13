"""Immutable contracts for user-controlled browser previews."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping


class PreviewState(str, Enum):
    OPEN = "open"
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


_TERMINAL_STATES = {
    PreviewState.COMPLETED,
    PreviewState.CANCELLED,
    PreviewState.EXPIRED,
}


@dataclass(frozen=True)
class PreviewLease:
    lease_id: str
    session_id: str
    run_id: str
    origin: str = field(repr=False)
    bearer_token: str = field(repr=False, compare=False)
    created_at: float
    expires_at: float
    state: PreviewState = PreviewState.OPEN

    @property
    def terminal(self) -> bool:
        return self.state in _TERMINAL_STATES

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "origin_hash": hashlib.sha256(self.origin.encode("utf-8")).hexdigest(),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "state": self.state.value,
            "terminal": self.terminal,
        }


@dataclass(frozen=True)
class PreviewFrame:
    sequence: int
    media_type: str
    data: bytes = field(repr=False)
    width: int
    height: int


@dataclass(frozen=True)
class PreviewInputEvent:
    kind: str
    sequence: int
    x: float | None = None
    y: float | None = None
    button: int = 0
    text: str | None = field(default=None, repr=False)
    key: str | None = None
    delta_x: float = 0.0
    delta_y: float = 0.0
    width: int | None = None
    height: int | None = None

    @classmethod
    def from_untrusted(cls, payload: Mapping[str, Any]) -> "PreviewInputEvent":
        kind = str(payload.get("kind") or "").strip().lower()
        if kind not in {"pointer", "keyboard", "scroll", "resize"}:
            raise ValueError("Unsupported preview input kind")
        sequence = _bounded_int(payload.get("sequence"), "sequence", minimum=0)
        text_value = payload.get("text")
        text = None if text_value is None else str(text_value)
        if text is not None and len(text) > 4096:
            raise ValueError("Preview keyboard payload is too large")
        key_value = payload.get("key")
        key = None if key_value is None else str(key_value)
        if key is not None and len(key) > 64:
            raise ValueError("Preview key value is too large")

        x = _optional_number(payload.get("x"), "x", minimum=0.0)
        y = _optional_number(payload.get("y"), "y", minimum=0.0)
        if kind == "pointer" and (x is None or y is None):
            raise ValueError("Pointer input requires x and y")

        width = _optional_int(payload.get("width"), "width", minimum=1)
        height = _optional_int(payload.get("height"), "height", minimum=1)
        if kind == "resize" and (width is None or height is None):
            raise ValueError("Resize input requires width and height")

        return cls(
            kind=kind,
            sequence=sequence,
            x=x,
            y=y,
            button=_bounded_int(payload.get("button", 0), "button", minimum=0, maximum=2),
            text=text,
            key=key,
            delta_x=_number(payload.get("delta_x", 0.0), "delta_x"),
            delta_y=_number(payload.get("delta_y", 0.0), "delta_y"),
            width=width,
            height=height,
        )


def _number(value: Any, name: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(result) or abs(result) > 1_000_000:
        raise ValueError(f"{name} is outside the accepted range")
    if minimum is not None and result < minimum:
        raise ValueError(f"{name} is outside the accepted range")
    return result


def _optional_number(value: Any, name: str, *, minimum: float | None = None) -> float | None:
    if value is None:
        return None
    return _number(value, name, minimum=minimum)


def _bounded_int(
    value: Any,
    name: str,
    *,
    minimum: int,
    maximum: int = 2_147_483_647,
) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if result < minimum or result > maximum:
        raise ValueError(f"{name} is outside the accepted range")
    return result


def _optional_int(value: Any, name: str, *, minimum: int) -> int | None:
    if value is None:
        return None
    return _bounded_int(value, name, minimum=minimum, maximum=16_384)
