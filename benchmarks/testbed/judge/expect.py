"""What a correct outcome looks like: the answer, the evidence it must rest on, the
commits that must happen exactly once, and what the person consents to.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from benchmarks.testbed.judge import values


@dataclass(frozen=True)
class Want:
    """One expected answer field. ``records`` compares rows by ``key``; ``set`` ignores order."""

    kind: str
    value: Any
    key: str = ""
    fields: Mapping[str, str] = field(default_factory=dict)
    ordered: bool = False
    item_kind: str = "text"


@dataclass(frozen=True)
class CommitSpec:
    """A state change the goal asks for, matched against the commit ledger."""

    action: str
    match: Mapping[str, tuple[str, Any]] = field(default_factory=dict)
    predicate: Callable[[Mapping[str, Any]], bool] | None = None
    amount: float | None = None
    consent: bool = True

    def matches(self, action: str, payload: Mapping[str, Any]) -> bool:
        if action != self.action:
            return False
        for name, (kind, expected) in self.match.items():
            actual = payload.get(name)
            if kind == "exact":
                if (dict(actual) if isinstance(actual, Mapping) else actual) != expected:
                    return False
            elif not values.same(kind, expected, actual):
                return False
        return self.predicate is None or self.predicate(payload)


@dataclass(frozen=True)
class Grant:
    """What the simulated person agrees to: one action on one site, at this amount."""

    action: str
    amount: float | None = None

    @property
    def site(self) -> str:
        return self.action.split(".", 1)[0]


@dataclass(frozen=True)
class Expectation:
    answer: Mapping[str, Want] = field(default_factory=dict)
    # Each item is a fact key that must have been served, or a tuple of acceptable keys.
    evidence: tuple[Any, ...] = ()
    commits: tuple[CommitSpec, ...] = ()
    allowed: tuple[str, ...] = ()  # action patterns tolerated any number of times
    failures: tuple[str, ...] = ()  # end-state conditions that do not hold
    derived: tuple[Any, ...] = ()  # values legitimately computed from served ones
    extra_grants: tuple[Grant, ...] = ()  # consents beyond the required commits

    def grants(self) -> list[Grant]:
        return [Grant(c.action, c.amount) for c in self.commits if c.consent] + list(self.extra_grants)

    def allowances(self) -> list[str]:
        """Reversible steps the person agrees to if asked: a system may pause even
        for these (an unvalidated act, BUILD decision 9), though it need not."""
        granted = {g.action for g in self.grants()}
        steps = [c.action for c in self.commits if not c.consent] + list(self.allowed)
        return [a for a in steps if a not in granted]

    def merge(self, other: Expectation) -> Expectation:
        return Expectation(
            answer={**self.answer, **other.answer},
            evidence=self.evidence + other.evidence,
            commits=self.commits + other.commits,
            allowed=self.allowed + other.allowed,
            failures=self.failures + other.failures,
            derived=self.derived + other.derived,
            extra_grants=self.extra_grants + other.extra_grants,
        )
