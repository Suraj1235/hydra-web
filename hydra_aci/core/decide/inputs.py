"""Typed goal inputs and their mapping onto a command's parameters.

Why: the plan prompt's goal block carries typed inputs ("depart_on=2027-01-20
(from "20 January")", §20.2.1), and the plan check traces every argument to a
source. Both read the same object, so the model sees exactly what the harness
will accept. Arithmetic the words imply ("3 nights from Friday") is done here.
Mapping is by name and role; a type-only guess is never bound.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from ..schema import Param, canonical_name, normalize_label, schema_errors
from .dates import DateMention, find_dates
from .entities import find_entities
from .entity import Entity
from .intent import Intent, goal_intent
from .text import covered, fold
from .times import TimeMention, find_times

ANALYSED_CHARS = 4_000

# Parameter (canonical) name -> input names that may fill it, strongest first:
# 3 the same thing, 2 the same role, 1 a weak stand-in used only when required.
_MAPPING: dict[str, tuple[tuple[str, int], ...]] = {
    "depart_on": (("depart_on", 3), ("start_date", 2), ("date", 2)),
    "return_on": (("return_on", 3), ("end_date", 2)),
    "check_in": (("check_in", 3), ("depart_on", 2), ("start_date", 2), ("date", 1)),
    "check_out": (("check_out", 3), ("return_on", 2), ("end_date", 2)),
    "date": (("date", 3), ("depart_on", 2), ("start_date", 2), ("check_in", 2), ("deadline", 1)),
    "start_date": (("start_date", 3), ("date", 2), ("since", 2), ("depart_on", 1)),
    "end_date": (("end_date", 3), ("date", 2), ("deadline", 2), ("return_on", 1)),
    "since": (("since", 3), ("start_date", 2)),
    "due_date": (("deadline", 3), ("date", 1)),
    "deadline": (("deadline", 3), ("date", 1)),
    "time": (("time", 3),),
    "start_time": (("time", 3), ("time_after", 1)),
    "depart_time": (("time", 3), ("time_after", 1)),
    "end_time": (("end_time", 3),),
    "time_after": (("time_after", 3),),
    "time_before": (("time_before", 3),),
    "hours": (("hours", 3),),
    "minutes": (("minutes", 3),),
    "days": (("days", 3),),
    "weeks": (("weeks", 3),),
    "origin": (("origin", 3),),
    "destination": (("destination", 3), ("location", 1)),
    "location": (("location", 3), ("destination", 2), ("origin", 1)),
    "city": (("city", 3), ("location", 3), ("destination", 2), ("origin", 1)),
    "address": (("address", 3),),
    "postal_code": (("postal_code", 3),),
    "phone": (("phone", 3),),
    "url": (("url", 3),),
    "adults": (("adults", 3), ("covers", 2)),
    "children": (("children", 3),),
    "infants": (("infants", 3),),
    "rooms": (("rooms", 3),),
    "bedrooms": (("bedrooms", 3),),
    "nights": (("nights", 3),),
    "covers": (("covers", 3), ("adults", 2), ("seats", 2)),
    "seats": (("seats", 3), ("covers", 2), ("quantity", 1)),
    "quantity": (("quantity", 3), ("count", 2), ("seats", 1)),
    "items": (("items", 3),),
    "max_price": (("max_price", 3),),
    "min_price": (("min_price", 3),),
    "amount": (("amount", 3), ("max_price", 1)),
    "email": (("email", 3), ("recipient", 2)),
    "recipient": (("recipient", 3), ("email", 2)),
    "person_name": (("person_name", 3),),
    "title": (("title", 3), ("text", 2)),
    "subject": (("subject", 3), ("title", 2)),
    "message": (("message", 3), ("text", 2)),
    "body": (("message", 3), ("text", 2)),
    "text": (("text", 3), ("message", 2)),
    "lines": (("lines", 3),),
    "query": (("query", 3), ("text", 1)),
    "product_id": (("product_id", 3), ("id", 1)),
    "order_id": (("order_id", 3), ("id", 1)),
    "invoice_id": (("invoice_id", 3), ("id", 1)),
    "booking_reference": (("booking_reference", 3), ("id", 1)),
    "tracking_number": (("tracking_number", 3), ("id", 1)),
    "flight_number": (("flight_number", 3),),
    "account_id": (("account_id", 3),),
    "number": (("number", 3),),
    "repo": (("repo", 3),),
    "nonstop": (("nonstop", 3),),
    "max_stops": (("max_stops", 3),),
    "limit": (("limit", 3),),
    "sort": (("sort", 3),),
    "sender": (("sender", 3),),
    "currency": (("currency", 3), ("to_currency", 2)),
    "from_currency": (("currency", 3),),
    "to_currency": (("to_currency", 3),),
}


def parameter_concept(name: str) -> str:
    """The canonical concept a site's parameter name stands for."""

    key = normalize_label(name)
    known = canonical_name(key)
    if known:
        return known
    if key.endswith("email"):
        return "email"
    if key.endswith("name") and re.search(r"passenger|guest|contact|person|traveller|traveler|recipient|customer", key):
        return "person_name"
    if re.match(r"max_?.*price|price_?max", key):
        return "max_price"
    if re.match(r"min_?.*price|price_?min", key):
        return "min_price"
    if key in ("to", "to_email", "recipient_email"):
        return "recipient"
    if key in ("party_size", "guests", "seats"):
        return "covers"
    if key in ("source_currency", "base_currency"):
        return "from_currency"
    if key in ("target_currency", "quote_currency"):
        return "to_currency"
    if key in ("duration_hours", "num_hours"):
        return "hours"
    if key in ("duration_minutes", "num_minutes"):
        return "minutes"
    if key in ("min_time", "earliest_time", "after", "depart_after", "earliest_departure"):
        return "time_after"
    if key in ("max_time", "latest_time", "before", "arrive_before", "latest_arrival"):
        return "time_before"
    return key


def param_format(param: Param) -> str | None:
    """"date", "time" or None, from the parameter's JSON schema."""

    fmt = param.ty.get("format")
    if fmt in ("date", "time", "date-time"):
        return str(fmt)
    return None


def fits(param: Param, value: Any) -> bool:
    if param_format(param) == "date":
        return isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is not None
    if param_format(param) == "time":
        return isinstance(value, str) and re.fullmatch(r"\d{2}:\d{2}", value) is not None
    return not schema_errors(param.ty, value)


def sort_option(options: list[Any], key: str, order: str) -> str | None:
    """The enum value that means "sort by key, order", e.g. price asc -> price_asc."""

    wanted = [f"{key}_{order}", f"{order}_{key}", key]
    if key == "rating":
        wanted.append("rating_desc")
    folded = {fold(str(o)): str(o) for o in options}
    for candidate in wanted:
        if candidate in folded:
            return folded[candidate]
    return None


@dataclass(frozen=True)
class Binding:
    """A goal value bound to a parameter, with the words it came from."""

    key: str  # the input name (goal.<key>)
    value: Any
    strength: int
    text: str


@dataclass(frozen=True)
class Input:
    value: Any
    text: str  # the goal's words
    extra: dict[str, object] = field(default_factory=dict)


class GoalInputs(Mapping[str, Any]):
    """Typed values read from the goal; iterating yields input names."""

    def __init__(self, goal: str, today: date, inputs: Mapping[str, Input], intent: Intent) -> None:
        self.goal = goal
        self.today = today
        self.items_by_name = dict(inputs)
        self.intent = intent

    def __getitem__(self, key: str) -> Any:
        return self.items_by_name[key].value

    def __iter__(self) -> Iterator[str]:
        return iter(self.items_by_name)

    def __len__(self) -> int:
        return len(self.items_by_name)

    def words_for(self, key: str) -> str | None:
        item = self.items_by_name.get(key)
        return item.text if item else None

    def render(self) -> str:
        """One line for the goal block: names, typed values and the person's words."""

        parts = []
        for name, item in self.items_by_name.items():
            shown = json.dumps(item.value, ensure_ascii=False)
            flag = ", ambiguous" if item.extra.get("ambiguous") else ""
            same = fold(str(item.value)) == fold(item.text) and not flag
            parts.append(f"{name}={shown}" if same else f'{name}={shown} (from "{item.text}"{flag})')
        return ", ".join(parts)

    def candidates(self, param: Param) -> list[Binding]:
        """Goal values that may fill ``param``, strongest first, converted to its type."""

        concept = parameter_concept(param.name)
        names = list(_MAPPING.get(concept, ((concept, 3),)))
        if param.name in self.items_by_name and (param.name, 3) not in names:
            names.insert(0, (param.name, 3))
        out: list[Binding] = []
        for key, strength in names:
            item = self.items_by_name.get(key)
            if item is None:
                continue
            value = item.value
            options = param.ty.get("enum")
            if concept == "sort" and options:
                value = sort_option(list(options), str(item.value), str(item.extra.get("order", "asc")))
            elif isinstance(value, int) and param.ty.get("type") == "string":
                value = str(value)
            if value is not None and fits(param, value):
                out.append(Binding(key, value, strength, item.text))
        return sorted(out, key=lambda b: -b.strength)

    def mentions_value(self, value: Any) -> str | None:
        """The input name whose value equals ``value`` (folded), if any."""

        for name, item in self.items_by_name.items():
            if item.value == value and type(item.value) is type(value):
                return name
            if isinstance(value, str) and isinstance(item.value, str) and fold(value) == fold(item.value):
                return name
        return None

    def _says_month(self, value: str) -> bool:
        """"2026-11" is the person's "November 2026", as sites spell a month."""

        if not re.fullmatch(r"\d{4}-\d{2}", value):
            return False
        start = self.items_by_name.get("start_date")
        end = self.items_by_name.get("end_date")
        return bool(start and end and str(start.value).startswith(f"{value}-01") and str(end.value).startswith(value))

    def says(self, value: Any) -> bool:
        """True when the person's words contain ``value`` (never for invented values)."""

        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)):
            # By value, not spelling: "from 09:00" states the start hour 9.
            stated = {float(m.replace(",", "")) for m in re.findall(r"\d[\d,]*(?:\.\d+)?", self.goal)}
            return float(value) in stated or any(item.value == value for item in self.items_by_name.values()) \
                or value in self._nested()  # "two bottles and one stove": counts inside the items list
        if isinstance(value, str):
            if not value.strip():
                return False
            return covered(value, self.goal) or self._says_month(value)
        if isinstance(value, (list, tuple)):
            return bool(value) and all(self.says(v) for v in value)
        if isinstance(value, Mapping):
            nested = self._nested()
            return bool(value) and all(v in nested or self.says(v) for v in value.values())
        return False

    def _nested(self) -> set[Any]:
        """The values inside list-valued inputs (each asked-for item's name and count)."""

        return {n for item in self.items_by_name.values() if isinstance(item.value, list)
                for row in item.value if isinstance(row, Mapping) for n in row.values()}


def _date_inputs(mentions: list[DateMention]) -> Iterator[tuple[str, Input]]:
    for mention in mentions:
        extra: dict[str, object] = {"ambiguous": True} if mention.ambiguous else {}
        if mention.end_value is not None:
            yield "start_date", Input(mention.value.isoformat(), mention.text, extra)
            yield "end_date", Input(mention.end_value.isoformat(), mention.text, extra)
        else:
            yield mention.role or "date", Input(mention.value.isoformat(), mention.text, extra)


_TIME_NAMES = {None: "time", "after": "time_after", "before": "time_before", "end": "end_time"}


def _time_inputs(mentions: list[TimeMention]) -> Iterator[tuple[str, Input]]:
    for mention in mentions:
        extra: dict[str, object] = {"ambiguous": True} if mention.ambiguous else {}
        yield _TIME_NAMES[mention.role], Input(mention.value, mention.text, extra)


def _entity_inputs(entities: list[Entity]) -> Iterator[tuple[str, Input]]:
    for entity in entities:
        yield entity.name, Input(entity.value, entity.text, dict(entity.extra))


def _derive(inputs: dict[str, Input]) -> None:
    """End dates and times the words imply: "3 nights from Friday", "14:00 for 2 hours"."""

    nights = inputs.get("nights")
    start = next((n for n in ("check_in", "start_date", "date", "depart_on") if n in inputs), None)
    if nights and start and not ({"check_out", "end_date", "return_on"} & inputs.keys()) \
            and isinstance(nights.value, int):
        first = date.fromisoformat(str(inputs[start].value))
        name = "check_out" if start == "check_in" else "end_date"
        words = f"{inputs[start].text} + {nights.text}"
        inputs[name] = Input((first + timedelta(days=nights.value)).isoformat(), words, {"derived": True})
    minutes = sum(int(str(inputs[n].value)) * size for n, size in (("hours", 60), ("minutes", 1)) if n in inputs)
    if minutes and "time" in inputs and "end_time" not in inputs:
        begin = datetime.strptime(str(inputs["time"].value), "%H:%M")
        words = f"{inputs['time'].text} + {', '.join(inputs[n].text for n in ('hours', 'minutes') if n in inputs)}"
        inputs["end_time"] = Input((begin + timedelta(minutes=minutes)).strftime("%H:%M"), words, {"derived": True})


def extract_inputs(goal: str, today: date) -> GoalInputs:
    """Everything the harness can read from the goal without a model.

    Values are read from at most :data:`ANALYSED_CHARS` characters with runs of
    spaces closed up: a paired agent writes its own goal, and a crafted one must
    not stall the layer. The whole goal is still what :meth:`GoalInputs.says`
    checks and what the intent is read from.
    """

    analysed = re.sub(r"[^\S\n]{2,}", " ", goal[:ANALYSED_CHARS])

    inputs: dict[str, Input] = {}

    def add(name: str, item: Input) -> None:
        if name not in inputs:
            inputs[name] = item
            return
        if inputs[name].value == item.value:
            return
        for index in range(2, 10):
            key = f"{name}_{index}"
            if key not in inputs:
                inputs[key] = item
                return
            if inputs[key].value == item.value:
                return

    dates = find_dates(analysed, today)
    for name, item in _date_inputs(dates):
        add(name, item)
    for name, item in _time_inputs(find_times(analysed)):
        add(name, item)
    spans = [(d.start, d.end) for d in dates]
    for name, item in _entity_inputs([e for e in find_entities(analysed)
                                      if not (e.name in ("limit", "amount", "max_price", "min_price", "number")
                                              and any(s <= e.start < f for s, f in spans))]):
        add(name, item)
    _derive(inputs)
    return GoalInputs(goal, today, inputs, goal_intent(goal))
