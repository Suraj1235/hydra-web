"""The one place plan/ reaches into the decision layer.

Why: BUILD asks modules to meet through ``ports`` and ``schema``, and ports has
no interface yet for reading a goal. The Protocols below state exactly what the
plan check and the prompts use, and only this file imports
:mod:`hydra_aci.core.decide`, so a change there is fixed here. Imports are made
at the call, so plan/ and model/ still load while decide/ is being changed.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import date
from typing import Any, Protocol, runtime_checkable

from ..schema import Capability, Param, SideEffect


class GoalBinding(Protocol):
    """A goal value that may fill a parameter, with the person's words for it."""

    @property
    def key(self) -> str: ...
    @property
    def value(self) -> Any: ...
    @property
    def strength(self) -> int: ...
    @property
    def text(self) -> str: ...


class GoalIntent(Protocol):
    """Which writes the person's words ask for."""

    @property
    def known(self) -> bool: ...
    @property
    def read_only(self) -> bool: ...
    @property
    def requested(self) -> frozenset[SideEffect]: ...
    @property
    def forbidden(self) -> frozenset[SideEffect]: ...  # "do not check out": never, even behind a pause
    def permits(self, effect: SideEffect) -> bool: ...


def another_act(intent: Any, capability: Capability) -> str:
    """The asked verbs, when this write is none of them by its name (a trial reserved for "enrol me"); else ""."""

    from ..decide.intent import act_labels, is_basket_step, same_act

    actions = getattr(intent, "actions", ())
    labels = act_labels(capability)
    if not actions or is_basket_step(labels) or any(same_act(a.word, labels) for a in actions):
        return ""
    return ", ".join(a.word for a in actions)


@runtime_checkable
class GoalFacts(Protocol):
    """Typed values read from the goal; also a mapping of input name to value."""

    goal: str
    today: date

    @property
    def intent(self) -> GoalIntent: ...
    def candidates(self, param: Param) -> Sequence[GoalBinding]: ...
    def says(self, value: Any) -> bool: ...
    def mentions_value(self, value: Any) -> str | None: ...
    def render(self) -> str: ...
    def __getitem__(self, key: str) -> Any: ...
    def __iter__(self) -> Iterator[str]: ...
    def __len__(self) -> int: ...


class GoalReader(Protocol):
    def __call__(self, goal: str, today: date) -> GoalFacts: ...


def read_goal(goal: str, today: date) -> GoalFacts:
    """Typed inputs and intent from the person's words, without a model."""

    from ..decide.inputs import extract_inputs

    return extract_inputs(goal, today)


def label_writes(label: str) -> frozenset[SideEffect]:
    """The write classes an element's own words name ("Delete account")."""

    from ..decide.intent import goal_intent

    return goal_intent(label).requested


def id_producers(param: Param, consumer: Capability, pool: Sequence[Capability]) -> list[Capability]:
    """Read commands whose results could supply an id-like parameter."""

    from ..decide.graph import producers

    return producers(param, consumer, pool)


def concept(name: str) -> str:
    """The canonical concept a site's parameter name stands for."""

    from ..decide.inputs import parameter_concept

    return parameter_concept(name)


def value_format(param: Param) -> str | None:
    from ..decide.inputs import param_format

    return param_format(param)


def fits(param: Param, value: Any) -> bool:
    from ..decide.inputs import fits as decide_fits

    return decide_fits(param, value)


def sort_value(options: list[Any], key: str, order: str) -> str | None:
    """The listed sort option meaning "sort by key, order"."""

    from ..decide.inputs import sort_option

    return sort_option(options, key, order)


def sort_order(facts: GoalFacts | None) -> str:
    """"asc" or "desc", as the goal's words ask."""

    item = getattr(facts, "items_by_name", {}).get("sort") if facts is not None else None
    return str(item.extra.get("order", "asc")) if item is not None else "asc"


def parse_day(text: str, today: date) -> date | None:
    from ..decide.dates import parse_date

    return parse_date(text, today)


def fold(text: str) -> str:
    """Casefold, Latin accents stripped."""

    from ..decide.text import fold as decide_fold

    return decide_fold(text)


def content_terms(text: str) -> set[str]:
    """Stemmed words without function words."""

    from ..decide.text import content_terms as decide_terms

    return decide_terms(text)


def asks_an_extreme(goal: str) -> bool:
    """"Cheapest", "at least 2 seats": which row is meant is arithmetic over the facts."""

    from ..decide.choose import superlative

    return superlative(goal)
