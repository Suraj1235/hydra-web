"""Rate and reputation: the waits a site asks for, and how long a failed route rests.

Why: §13.8.4 and §16.2 say rate limits are waited out and never worked around,
and §16.8.1 item 3 caps exploration so a failing route is not retried on every
visit. This module only reads what the site said and computes times; the
subsystem waits, and the kernel's shared buckets pace.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from ..schema import constants

__all__ = ["RateSignal", "parse_rate_headers", "rest_after", "wait_cap"]

_MAX_WAIT_S = 86_400.0
_EPOCH_FLOOR = 1_000_000_000.0  # a reset this large is a Unix time, not a delta
_PARAM = re.compile(r"(?:^|[;,\s])(a|r|remaining|w|t|reset)\s*=\s*(\d+(?:\.\d+)?)", re.I)
_REST_BASE = timedelta(hours=1)  # ours: a failed route rests 1 h, 4 h, 16 h, ... at most 7 days
_REST_MAX = timedelta(days=7)


@dataclass(frozen=True)
class RateSignal:
    retry_after_s: float | None = None
    remaining: float | None = None  # quota left in the window
    reset_s: float | None = None  # seconds until the window allows more

    @property
    def exhausted(self) -> bool:
        return self.remaining is not None and self.remaining <= 0

    @property
    def wait_s(self) -> float | None:
        """How long the site asked us to stay away, or None when it asked nothing."""

        if self.retry_after_s is not None:
            return self.retry_after_s
        return self.reset_s if self.exhausted else None


def _number(value: str) -> float | None:
    try:
        number = float(value.strip())
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _retry_after(value: str, now: datetime) -> float | None:
    number = _number(value)  # a decimal is honoured too: never wait less than asked
    if number is not None:
        return min(number, _MAX_WAIT_S)
    try:
        when = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return min(max(0.0, (when - now).total_seconds()), _MAX_WAIT_S)


def parse_rate_headers(headers: Mapping[str, str], now: datetime) -> RateSignal:
    """``Retry-After``, the IETF ``RateLimit`` drafts and the common ``X-RateLimit`` forms."""

    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    retry = _retry_after(lower["retry-after"], now) if "retry-after" in lower else None
    remaining: float | None = None
    reset: float | None = None
    # draft-ietf-httpapi-ratelimit-headers: -12 writes a= and w=, -08 r= and t=, -07 remaining= and reset=.
    for name, value in _PARAM.findall(lower.get("ratelimit", "")):
        number = float(value)
        if name.lower() in ("a", "r", "remaining"):
            remaining = number if remaining is None else min(remaining, number)
        else:
            reset = number if reset is None else max(reset, number)
    for prefix in ("ratelimit", "x-ratelimit", "x-rate-limit"):
        if remaining is None and f"{prefix}-remaining" in lower:
            remaining = _number(lower[f"{prefix}-remaining"])
        if reset is None and f"{prefix}-reset" in lower:
            reset = _number(lower[f"{prefix}-reset"])
    if reset is not None and reset >= _EPOCH_FLOOR:
        reset = max(0.0, reset - now.timestamp())
    return RateSignal(retry, remaining, None if reset is None else min(reset, _MAX_WAIT_S))


def wait_cap(attended: bool) -> float:
    """The longest silent wait; a longer one is reported with the site's time (§13.8.4)."""

    return constants.RATE_SILENT_WAIT_ATTENDED_S if attended else constants.RATE_SILENT_WAIT_UNATTENDED_S


def rest_after(failures: int) -> timedelta:
    """How long a route that failed ``failures`` times in a row is not tried again."""

    return min(_REST_BASE * 4 ** max(0, min(failures, 10) - 1), _REST_MAX)
