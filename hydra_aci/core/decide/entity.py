"""One value read from the goal, with the person's words it came from."""

from __future__ import annotations

from dataclasses import dataclass, field

from .lang import languages
from .text import fold_offsets


@dataclass(frozen=True)
class Entity:
    """``name`` is the canonical input name; ``value`` is JSON."""

    name: str
    value: object
    start: int
    end: int
    text: str
    extra: dict[str, object] = field(default_factory=dict)


class Source:
    """The goal and its folded form, with offsets back to the person's words."""

    def __init__(self, goal: str) -> None:
        self.goal = goal
        self.folded, self.offsets = fold_offsets(goal)
        self.langs = languages(goal)

    def span(self, start: int, end: int) -> tuple[int, int]:
        """A folded span as offsets into the goal."""

        return self.offsets[start], self.offsets[end - 1] + 1

    def entity(self, name: str, value: object, start: int, end: int, **extra: object) -> Entity:
        """An entity found on the folded text at ``start:end``."""

        a, b = self.span(start, end)
        return Entity(name, value, a, b, self.goal[a:b].strip(), dict(extra))

    def quoted(self, name: str, value: object, start: int, end: int, **extra: object) -> Entity:
        """An entity found on the original text."""

        return Entity(name, value, start, end, self.goal[start:end].strip(), dict(extra))
