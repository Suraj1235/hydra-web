"""Value binding and field source (Table 26): which field holds a value, what fills a field.

Why abstain on doubt: an ambiguous binding pauses rather than guesses (SPN-59);
a value two captured fields hold, or a field two sources could fill, returns None.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from ..schema import Param, SourcePolicy, Verdict, canonical_name, normalize_label
from .donecheck import _same_value
from .inputs import GoalInputs, fits, parameter_concept
from .numbers import AMOUNT, parse_amount
from .text import fold


def _leaves(value: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, Mapping):
        for key, child in value.items():
            yield from _leaves(child, f"{path}.{key}" if path else str(key))
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            yield from _leaves(child, f"{path}[{index}]")
    else:
        yield path, value


def _holds(raw: Any, shown: str) -> bool:
    """Whether a captured value is what the screen shows: as written, as a number (cents too) or date."""

    if raw is None or isinstance(raw, bool):
        return False
    if fold(str(raw)) == fold(shown):
        return True
    if isinstance(raw, (int, float)):
        numbers = [parse_amount(n) for n in re.findall(AMOUNT, shown)]
        return len(numbers) == 1 and (numbers[0] == raw or (isinstance(raw, int) and numbers[0] == raw / 100))
    if isinstance(raw, str) and len(raw) >= 8 and raw[:4].isdigit() and raw[4:5] == "-":
        try:
            day = date.fromisoformat(raw[:10])
        except ValueError:
            return False
        return _same_value(shown, day.isoformat()) is Verdict.PASSED
    return False


def bind_value(shown: str, captured: Any) -> str | None:
    """The one captured field (``items[0].price``) holding a value seen on screen."""

    if not fold(shown):
        return None
    found = [path for path, raw in _leaves(captured) if _holds(raw, shown)]
    return found[0] if len(found) == 1 else None


@dataclass(frozen=True)
class FieldSource:
    source: SourcePolicy
    key: str  # goal input, saved name or result path
    value: Any


def field_source(param: Param, *, inputs: GoalInputs | None = None, results: Mapping[str, Any] | None = None,
                 saved: Mapping[str, Any] | None = None, options: Sequence[Any] = ()) -> FieldSource | None:
    """Which traced source fills a field: the goal's words, a saved value, one earlier result
    or the only offered option; None when nothing or more than one could."""

    if param.source_policy is SourcePolicy.PERSON_ASK:
        return None
    concept = parameter_concept(param.name)
    if inputs is not None:
        candidates = inputs.candidates(param)
        if candidates and candidates[0].strength >= 2:
            return FieldSource(SourcePolicy.GOAL, candidates[0].key, candidates[0].value)
    for name, value in (saved or {}).items():
        if (canonical_name(normalize_label(name)) or name) == concept and fits(param, value):
            return FieldSource(SourcePolicy.PERSON_SAVED, name, value)
    if param.source_policy is SourcePolicy.PAGE_OPTION and len(options) == 1 and fits(param, options[0]):
        return FieldSource(SourcePolicy.PAGE_OPTION, "option", options[0])
    matches = [(path, value) for path, value in _leaves(results or {})
               if parameter_concept(path.rsplit(".", 1)[-1].split("[")[0]) == concept and fits(param, value)]
    if len({repr(v) for _, v in matches}) == 1:
        return FieldSource(SourcePolicy.PAGE_OPTION, matches[0][0], matches[0][1])
    return None
