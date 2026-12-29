"""Choosing among offered options from typed facts and the question's words.

Why: "the cheapest nonstop" over typed results is arithmetic, not a model call.
The rules answer only when they understand every constraint they were given:
a negation, an unknown ordinal, mixed currencies, a missing fact or a tie make
them abstain, which costs one choose call, never a wrong action.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from ..ports import Option
from .dates import find_dates
from .entities import find_entities
from .money import SYMBOLS
from .numbers import AMOUNT, parse_amount
from .text import content_terms, fold
from .times import find_times

_FACT_NAMES = {"price": ("price", "fare", "total", "amount", "cost", "price_per_night", "preis", "precio"),
               "rating": ("rating", "score", "stars"),
               "time": ("depart_time", "time", "start_time", "depart", "start", "departure_time"),
               "date": ("date", "published", "created_at", "updated_at", "depart_on", "due_date", "due",
                        "due_on"),
               "duration": ("duration", "travel_time", "duration_minutes"), "stops": ("stops", "number_of_stops")}
_ORDINALS = {"second": 1, "2nd": 1, "third": 2, "3rd": 2}
NEGATION = re.compile(r"(?<![a-z])(?:not|no(?!n)|without|except|excluding|don't|avoid|other than|rather than|"
                      r"anything but|all but|but not|nicht|kein|sin|sans|senza|sem|ohne)(?![a-z])")
_COMPARATIVE = re.compile(r"(?<![a-z])(?:above|below|under(?! (?:the |my |a )?name)|over|at least|at most|more than|"
                          r"less than|up to|within|before|after|between|near|rated \d|minimum|maximum)(?![a-z])")
#: "near La Chaux-de-Fonds" names a place the text says; it is not a bound to compute.
_NEAR_PLACE = re.compile(r"(?<![A-Za-z])near (?:[A-Z][\w\u2019'-]*)(?:[ -](?:(?:de|la|le|les|von|am|of|upon|sur) )*[A-Z][\w\u2019'-]*)*")
#: "at least 2 seats", "no more than 1 stop": a bound on the field the noun names.
_COUNT_BOUND = re.compile(r"(?<![a-z])(at least|no fewer than|a minimum of|minimum of|at most|no more than|"
                          r"up to|a maximum of|maximum of) (\d+) ([a-z]{3,})")
#: "that has seats", "not sold out": only options with something left.
_STOCKED = re.compile(r"(?<![a-z])(?:has|have|having|with) (?:still |enough |free |open |any )?"
                      r"(?:seats|tickets|places|spots|rooms|availability)(?![a-z])|(?<![a-z])not sold out(?![a-z])")
_WANTED = re.compile(r"(?<![a-z0-9])(\d{1,2}) (?:tickets|seats|places|spots)(?![a-z])")
_LEFT = ("seat", "ticket", "place", "spot", "room", "availab", "stock")  # the fields that count what is left
#: An address says where to look, not which row to take.
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.I)
_OTHER_ORDINAL = re.compile(r"(?<![a-z])(?:fourth|fifth|\dth|last(?! (?:week|month|year|night))|middle)(?![a-z])")
_GENERIC = frozenset("""option options offer offers result results one flight flights item items product products
choose pick select take want which the cheapest best most lowest highest first earliest latest fastest shortest
nonstop non stop direct price rating time date than under over please""".split())


def _currencies(value: Any) -> set[str]:
    if isinstance(value, Mapping):
        code = value.get("currency")
        return {str(code).upper()} if code else set()
    found = re.findall(r"(?i)(?<![a-z])(?:us\$|a\$|c\$|r\$|\$|€|£|¥|₹|chf|usd|eur|gbp|inr|jpy|cny)", str(value))
    return {SYMBOLS.get(f.lower(), f.upper()) for f in found}


def _value(key: str, raw: Any) -> float | None:
    if isinstance(raw, Mapping):
        raw = raw.get("amount", raw.get("value"))
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw)
    if key == "time":
        iso = re.match(r"^\d{4}-(\d\d)-(\d\d)[T ](\d\d):(\d\d)", text)
        if iso:
            return float("".join(iso.groups()))
        times = find_times(text)
        return float(times[0].value.replace(":", "")) if len(times) == 1 and not times[0].ambiguous else None
    if key == "date":
        dates = find_dates(text, date(2000, 1, 1))
        return float(dates[0].value.toordinal()) if len(dates) == 1 and str(dates[0].value.year) in text else None
    if key == "duration":
        hm = re.fullmatch(r"\s*(?:(\d+)\s*h(?:ours?)?)?\s*(?:(\d+)\s*(?:m|min|minutes?))?\s*", text)
        if hm and (hm[1] or hm[2]):
            return float(int(hm[1] or 0) * 60 + int(hm[2] or 0))
        clock = re.fullmatch(r"\s*(\d{1,2}):(\d\d)\s*", text)
        return float(int(clock[1]) * 60 + int(clock[2])) if clock else None
    numbers = re.findall(AMOUNT, text)
    parsed = parse_amount(numbers[0]) if len(numbers) == 1 else None
    return None if parsed is None else float(parsed)


_PER_PERIOD = ("monthly", "yearly", "weekly", "daily", "nightly", "hourly")  # "CHF 39 a month" is its price
_UNIT_PRICE = re.compile(r"(?<![a-z])per (?:(?P<kg>kg|kilo(?:gram)?)|(?P<l>lit(?:re|er)|l))(?![a-z])")
_LOWEST = re.compile(r"(?<![a-z])(?:cheapest|lowest|least expensive|best value|smallest)(?![a-z])")
_HIGHEST = re.compile(r"(?<![a-z])(?:most expensive|highest|priciest|largest)(?![a-z])")


def by_unit_price(question: str, options: Sequence[Option]) -> str | None:
    """"lowest price per kilogram": price over weight or volume, computed here and never by a model."""

    text = fold(question)
    unit, low, high = _UNIT_PRICE.search(text), _LOWEST.search(text), _HIGHEST.search(text)
    if unit is None or (low is None) == (high is None):
        return None
    field = "weight_kg" if unit["kg"] else "volume_l"
    ratios: dict[str, float] = {}
    for option in options:
        price, _ = fact(option, "price")
        size = option.facts.get(field)
        if price is None or not isinstance(size, (int, float)) or size <= 0:
            return None
        ratios[option.id] = price / size
    ordered = sorted(ratios, key=lambda i: ratios[i], reverse=high is not None)
    if len(ordered) > 1 and ratios[ordered[0]] == ratios[ordered[1]]:
        return None
    return ordered[0] if ordered else None


def fact(option: Option, key: str) -> tuple[float | None, set[str]]:
    """The option's value for a sort key, with any currency it names."""

    names = _FACT_NAMES[key]
    for name, raw in option.facts.items():
        folded = fold(name).replace(" ", "_")
        if folded in names or (key == "price" and ("price" in folded or folded in _PER_PERIOD)):
            return _value(key, raw), _currencies(raw) if key == "price" else set()
    return None, set()


def _stops_free(option: Option) -> bool | None:
    for name, raw in option.facts.items():
        if fold(name) in ("nonstop", "non stop", "direct") and isinstance(raw, bool):
            return raw
    value, _ = fact(option, "stops")
    return None if value is None else value == 0


def _words(option: Option) -> set[str]:
    values = " ".join(str(v) for v in option.facts.values() if isinstance(v, str))
    return content_terms(f"{option.label} {values}")


_NAME_FACTS = ("title", "name", "label")


def _selecting_words(option: Option, wanted: set[str]) -> set[str]:
    """What may narrow an ordered choice: an item's own name only when two of the words match it."""

    if not option.facts:
        return _words(option)
    words: set[str] = set()
    for name, raw in option.facts.items():
        terms = content_terms(str(raw)) if isinstance(raw, str) else set()
        if fold(name) not in _NAME_FACTS or len(terms & wanted) >= 2:
            words |= terms
    return words


def discriminators(question: str, options: Sequence[Option]) -> dict[str, set[str]]:
    """Question words that some options say and others do not."""

    wanted = content_terms(question) - _GENERIC
    ordered = any(e.name == "sort" for e in find_entities(question))
    said = {o.id: _selecting_words(o, wanted) if ordered else _words(o) for o in options}
    return {word: {i for i, words in said.items() if word in words} for word in wanted
            if 0 < sum(word in words for words in said.values()) < len(options)}


def _count_of(option: Option, noun: str) -> float | None:
    """The numeric fact whose name says ``noun`` (seats_left for "seats"); None unless exactly one does."""

    stem = noun[:-1] if noun.endswith("s") else noun
    named = [raw for name, raw in option.facts.items() if stem in fold(name).replace("_", "").replace(" ", "")]
    if len(named) != 1 or isinstance(named[0], bool):
        return None
    return _value("count", named[0])


def _count_bounds(text: str, pool: list[Option]) -> tuple[list[Option], str] | None:
    """``pool`` under every "at least N things", and the text with those phrases removed; None if one is unclear."""

    for match in _COUNT_BOUND.finditer(text):
        phrase, bound, noun = match.group(1), float(match.group(2)), match.group(3)
        counts = {o.id: _count_of(o, noun) for o in pool}
        if any(v is None for v in counts.values()):
            return None
        atleast = phrase in ("at least", "no fewer than", "a minimum of", "minimum of")
        pool = [o for o in pool if ((counts[o.id] or 0.0) >= bound if atleast else (counts[o.id] or 0.0) <= bound)]
        text = text.replace(match.group(0), " ")
    return pool, text


def _left(option: Option) -> float | None:
    """What is left of an option (seats_left, available, in_stock); None unless exactly one field says."""

    named = [raw for name, raw in option.facts.items() if any(stem in fold(name) for stem in _LEFT)]
    if len(named) != 1:
        return None
    if isinstance(named[0], bool):
        return float("inf") if named[0] else 0.0
    return _value("count", named[0])


def _stocked(question: str, pool: list[Option]) -> list[Option] | None:
    """``pool`` with enough left when the question asks for it; None when no field says."""

    text = fold(question)
    if not _STOCKED.search(text):
        return pool
    wanted = _WANTED.search(text)
    need = float(wanted[1]) if wanted else 1.0
    left = {o.id: _left(o) for o in pool}
    if any(v is None for v in left.values()):
        return None
    return [o for o in pool if (left[o.id] or 0.0) >= need]


def satisfying(question: str, options: Sequence[Option]) -> list[Option] | None:
    """Options meeting every stated constraint, or None when one cannot be checked."""

    question = _URL.sub(" ", question)
    entities = find_entities(question)
    pool = list(options)
    if any(e.name == "nonstop" for e in entities):
        direct = {o.id: _stops_free(o) for o in pool}
        if any(v is None for v in direct.values()):
            return None
        pool = [o for o in pool if direct[o.id]]
    for entity in entities:
        if entity.name not in ("max_price", "min_price", "threshold") or not isinstance(entity.value, (int, float)):
            continue
        prices = {o.id: fact(o, "price") for o in pool}
        stated = {str(entity.extra["currency"])} if "currency" in entity.extra else set()
        if any(v is None or (stated and c and c != stated) for v, c in prices.values()):
            return None
        bound, minimum = float(entity.value), entity.name == "min_price"
        pool = [o for o in pool if ((prices[o.id][0] or 0.0) >= bound if minimum else (prices[o.id][0] or 0.0) <= bound)]
    dates = find_dates(question, date(2000, 1, 1))
    if len(dates) == 1 and dates[0].end_value is None and str(dates[0].value.year) in question:  # one day, not a month
        days = {o.id: fact(o, "date")[0] for o in pool}
        if all(v is not None for v in days.values()):
            pool = [o for o in pool if days[o.id] == float(dates[0].value.toordinal())]
    stocked = _stocked(question, pool)
    counted = None if stocked is None else _count_bounds(fold(_NEAR_PLACE.sub(" ", question)), stocked)
    if counted is None:
        return None  # a bound on something no field states
    pool, rest = counted
    bounded = any(e.name in ("max_price", "min_price", "threshold") for e in entities)
    timed = any(e.name == "sort" and str(e.value) in ("time", "duration") for e in entities)
    if not bounded and not timed and _COMPARATIVE.search(rest):
        return None  # a condition none of the rules applied
    said = {t for o in options for t in _words(o)}
    spent = " ".join(e.text for e in entities) + " " + " ".join(d.text for d in dates) \
        + " " + " ".join(m.group(0) for m in _COUNT_BOUND.finditer(fold(question)))
    if any(n not in said and n not in fold(spent) for n in re.findall(r"\d+", fold(question))):
        return None  # a number none of the rules used
    for matching in discriminators(question, options).values():
        pool = [o for o in pool if o.id in matching]
    return pool


def narrowed(question: str, options: Sequence[Option]) -> list[Option] | None:
    """The options meeting the question's checkable limits (nonstop, price, counts), for a whole list or a count.

    None when it states none, or when the rows do not say enough to check one.
    """

    question = _URL.sub(" ", question)
    entities = find_entities(question)
    pool = list(options)
    stated = False
    if any(e.name == "nonstop" for e in entities):
        direct = {o.id: _stops_free(o) for o in pool}
        if any(v is None for v in direct.values()):
            return None
        pool, stated = [o for o in pool if direct[o.id]], True
    for entity in entities:
        if entity.name not in ("max_price", "min_price") or not isinstance(entity.value, (int, float)):
            continue
        prices = {o.id: fact(o, "price")[0] for o in pool}
        if any(v is None for v in prices.values()):
            return None
        bound, minimum = float(entity.value), entity.name == "min_price"
        pool = [o for o in pool if ((prices[o.id] or 0.0) >= bound if minimum else (prices[o.id] or 0.0) <= bound)]
        stated = True
    stocked = _stocked(question, pool)
    if stocked is None:
        return None
    if _STOCKED.search(fold(question)):
        pool, stated = stocked, True
    counted = _count_bounds(fold(question), pool)
    if counted is None:
        return None
    if counted[1] != fold(question):
        pool, stated = counted[0], True
    return pool if stated else None


def superlative(question: str) -> bool:
    """A question about an extreme, an order or a bound: facts answer it, word likeness must not."""

    text = fold(_NEAR_PLACE.sub(" ", question))
    return bool(_COMPARATIVE.search(text) or _OTHER_ORDINAL.search(text)
                or any(e.name == "sort" for e in find_entities(question)))


def rank_by_facts(question: str, options: Sequence[Option]) -> str | None:
    """"cheapest nonstop", "second earliest", "the Flex fare": answered from facts, or None."""

    if (unit := by_unit_price(question, options)) is not None:
        return unit
    text = fold(question)
    if NEGATION.search(text) or _OTHER_ORDINAL.search(text):
        return None
    entities = find_entities(question)
    sort = next(((str(e.value), str(e.extra.get("order", "asc"))) for e in entities if e.name == "sort"), None)
    if sort and sort[0] == "date" and any(fact(o, "date")[0] is None for o in options):
        sort = ("time", sort[1])
    pool = satisfying(question, options)
    if not pool:
        return None
    if sort is None:
        return pool[0].id if len(pool) == 1 and len(options) > 1 else None  # the constraints left one
    key, order = sort
    values = {o.id: fact(o, key) for o in pool}
    if any(v is None for v, _ in values.values()) or len({frozenset(c) for _, c in values.values() if c}) > 1:
        return None
    ordered = sorted(pool, key=lambda o: values[o.id][0] or 0.0, reverse=order == "desc")
    index = next((n for word, n in _ORDINALS.items() if re.search(rf"(?<![a-z0-9]){word}(?![a-z])", text)), 0)
    if index >= len(ordered):
        return None
    value = values[ordered[index].id][0]
    if sum(values[o.id][0] == value for o in ordered) > 1:
        return None  # a tie: the facts do not decide
    return ordered[index].id
