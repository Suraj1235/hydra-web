"""Bounded per-session resource accounting."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping


class BudgetExceeded(RuntimeError):
    """Raised before an operation would exceed a configured runtime budget."""


@dataclass(frozen=True)
class BudgetSnapshot:
    limits: Mapping[str, int | float]
    usage: Mapping[str, int | float]


class RuntimeBudgets:
    def __init__(self, **limits: int | float) -> None:
        for name, limit in limits.items():
            if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit < 0:
                raise ValueError(f"budget {name!r} must be a non-negative number")
        self._limits = dict(limits)
        self._usage: dict[str, int | float] = {name: 0 for name in limits}

    def consume(self, name: str, amount: int | float = 1) -> None:
        if name not in self._limits:
            raise KeyError(name)
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount < 0:
            raise ValueError("budget consumption must be a non-negative number")
        proposed = self._usage[name] + amount
        if proposed > self._limits[name]:
            raise BudgetExceeded(
                f"{name} budget exceeded: {proposed} > {self._limits[name]}"
            )
        self._usage[name] = proposed

    def remaining(self, name: str) -> int | float:
        if name not in self._limits:
            raise KeyError(name)
        return self._limits[name] - self._usage[name]

    def refund(self, name: str, amount: int | float = 1) -> None:
        """Roll back a reserved amount when the guarded operation does not commit."""

        if name not in self._limits:
            raise KeyError(name)
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount < 0:
            raise ValueError("budget refund must be a non-negative number")
        if amount > self._usage[name]:
            raise ValueError(f"cannot refund more {name} budget than was consumed")
        self._usage[name] -= amount

    def snapshot(self) -> BudgetSnapshot:
        return BudgetSnapshot(
            limits=MappingProxyType(dict(self._limits)),
            usage=MappingProxyType(dict(self._usage)),
        )
