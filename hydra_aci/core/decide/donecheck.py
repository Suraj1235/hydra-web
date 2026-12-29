"""Judge a postcondition against one observation, exact parts only (§13.5, SPN-48).

Why conservative: a false "passed" moves the plan on from a step that did not
happen, and on a write it can reach a commit in the wrong state. A part that the
observation cannot decide is unsure, never passed; a weak expectation is always
unsure; no model or similarity head ever passes a step (the doc's done-check
head must hold 99% precision first). Values are compared as values: "CHF 189.00"
equals 189 and "20 January 2027" equals "2027-01-20", so a site's formatting
never sends a step to repair.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from ..ports import Observation
from ..schema import (ElementDescriptor, Expectation, PredicateOp, ValuePredicate, Verdict, json_path_values,
                      url_matches)
from .dates import find_dates
from .numbers import AMOUNT, parse_amount
from .text import fold
from .times import find_times

_EPOCH = date(2000, 1, 1)  # only dates written with a year are compared, so the reference never matters
_NESTED_QUANTIFIER = re.compile(r"\([^()]*[+*}][^()]*\)\s*[+*{]")


def _same_value(value: Any, expected: Any) -> Verdict:
    if value == expected:
        return Verdict.PASSED
    if isinstance(expected, bool) or isinstance(value, bool):
        return Verdict.FAILED
    if isinstance(expected, (int, float)) and isinstance(value, str):
        numbers = re.findall(AMOUNT, value)
        if len(numbers) != 1:
            return Verdict.UNSURE if numbers else Verdict.FAILED
        return Verdict.PASSED if parse_amount(numbers[0]) == expected else Verdict.FAILED
    if isinstance(expected, str) and isinstance(value, (int, float)):
        return _same_value(expected, value)
    if not isinstance(expected, str):
        return Verdict.FAILED
    text = "" if value is None else str(value)
    if fold(text).strip() == fold(expected).strip():
        return Verdict.PASSED
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", expected):
        dates = find_dates(text, _EPOCH)
        if len(dates) != 1 or dates[0].ambiguous or str(dates[0].value.year) not in text:
            return Verdict.UNSURE  # written another way that cannot be read for certain
        return Verdict.PASSED if dates[0].value.isoformat() == expected else Verdict.FAILED
    if re.fullmatch(r"\d{2}:\d{2}", expected):
        times = find_times(text)
        if len(times) != 1 or times[0].ambiguous:
            return Verdict.UNSURE
        return Verdict.PASSED if times[0].value == expected else Verdict.FAILED
    return Verdict.FAILED


def _predicate(predicate: ValuePredicate, value: Any) -> Verdict:
    if predicate.ref is not None:
        return Verdict.UNSURE  # the bound value is not known here
    op, expected = predicate.op, predicate.expected
    text = "" if value is None else str(value)
    if op is PredicateOp.EMPTY:
        ok = value in (None, "", [], (), {})
    elif op is PredicateOp.NOT_EMPTY:
        ok = value not in (None, "", [], (), {})
    elif op is PredicateOp.EQUALS:
        return _same_value(value, expected)
    elif op is PredicateOp.CONTAINS:
        if expected in (None, ""):
            return Verdict.UNSURE
        ok = str(expected) in text or fold(str(expected)) in fold(text)
    elif op is PredicateOp.MATCHES:
        pattern = str(expected)
        if _NESTED_QUANTIFIER.search(pattern):
            return Verdict.UNSURE  # a pattern that can backtrack for ever is not run on page text
        try:
            ok = re.search(pattern, text[:10_000]) is not None
        except re.error:
            return Verdict.UNSURE
    else:
        if not isinstance(expected, (list, tuple)):
            return Verdict.UNSURE
        ok = any(_same_value(value, item) is Verdict.PASSED for item in expected)
    return Verdict.PASSED if ok else Verdict.FAILED


def _same_element(wanted: ElementDescriptor, seen: ElementDescriptor) -> bool:
    return (wanted.role == seen.role and fold(wanted.name or "") == fold(seen.name or "")
            and (wanted.row_key is None or wanted.row_key == seen.row_key))


def judge(expect: Expectation, observation: Observation) -> Verdict:
    """PASSED only when every exact part is decidable and true; any contradiction FAILED."""

    if not expect.is_exact:
        return Verdict.UNSURE
    verdicts: list[Verdict] = []
    element = observation.element
    if expect.element is not None:
        verdicts.append(Verdict.PASSED if element is not None and _same_element(expect.element, element)
                        else Verdict.UNSURE)
    if expect.element_gone is not None:
        verdicts.append(Verdict.FAILED if element is not None and _same_element(expect.element_gone, element)
                        else Verdict.UNSURE)
    if expect.url is not None:
        url = observation.value if observation.kind == "page" and isinstance(observation.value, str) else None
        verdicts.append(Verdict.UNSURE if url is None else
                        Verdict.PASSED if url_matches(expect.url, url) else Verdict.FAILED)
    if expect.value is not None:
        verdicts.append(_predicate(expect.value, observation.value) if observation.kind == "value"
                        else Verdict.UNSURE)
    if expect.response is not None:
        shape = expect.response
        if observation.status is None:
            verdicts.append(Verdict.UNSURE)
        elif not shape.status_ok(observation.status):
            verdicts.append(Verdict.FAILED)
        elif shape.path is None:
            verdicts.append(Verdict.PASSED)
        elif observation.value is None:
            verdicts.append(Verdict.UNSURE)
        else:
            found = json_path_values(observation.value, shape.path)
            if shape.predicate is None:
                verdicts.append(Verdict.PASSED if found else Verdict.FAILED)
            else:
                verdicts.append(Verdict.combine([_predicate(shape.predicate, v) for v in found])
                                if found else Verdict.FAILED)
    if expect.count is not None:
        verdicts.append(Verdict.UNSURE)  # needs the page before and after
    if expect.region_text is not None:
        verdicts.append(Verdict.PASSED if observation.text and fold(expect.region_text[1]) in fold(observation.text)
                        else Verdict.UNSURE)
    return Verdict.combine(verdicts)
