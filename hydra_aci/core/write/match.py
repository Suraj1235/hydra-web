"""Did the commit do what was approved? Compare the site's records with the bound values.

Why structural: the answer comes from what the site now holds, never from what
a page or a model says happened. A created record must be new since before the
send and agree on every field both name; a removed one must be gone or marked
so; a changed one must hold the new values. Two new matching records mean the
write happened twice, which the person must hear.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from ..schema import OperationVerb, canonical_json, jsonable
from .readback import Listing, Record

__all__ = ["Comparison", "Found", "compare_fields", "expected_fields", "find", "same_value", "target_id"]

_REMOVES = frozenset({OperationVerb.DELETE, OperationVerb.CANCEL})
_CHANGES = frozenset({OperationVerb.UPDATE})
GONE_STATES = frozenset({"cancelled", "canceled", "deleted", "removed", "void", "voided", "refunded",
                          "withdrawn", "closed"})
_SYNONYMS = {
    "total": ("total", "totalamount", "grandtotal", "totalprice", "amount", "charged", "amountcharged"),
    "to": ("to", "recipient", "recipients", "payee", "sendto", "emailto"),
    "quantity": ("quantity", "qty", "count"),
    "body": ("body", "message", "messagebody", "content", "note"),
    "subject": ("subject", "title"),
}
_CANON = {alias: name for name, aliases in _SYNONYMS.items() for alias in aliases}
_MONEY = re.compile(r"^\s*(?P<c1>CHF|EUR|USD|GBP|€|\$|£)?\s*(?P<n>[+-]?\d[\d.,' \u00a0\u202f]*)\s*"
                    r"(?P<c2>CHF|EUR|USD|GBP|€|\$|£)?\s*$", re.I)
_SYMBOL = {"€": "EUR", "$": "USD", "£": "GBP"}
_ISO_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T ][\d:.+Z-]*)?$")


def field_name(name: str) -> str:
    flat = re.sub(r"[^a-z0-9]", "", name.lower().removeprefix("arg.").rsplit(".", 1)[-1])
    return _CANON.get(flat, flat)


def _money(value: Any) -> tuple[float, str | None] | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value), None
    if isinstance(value, Mapping) and "amount" in value:
        inner = _money(value["amount"])
        currency = value.get("currency")
        return None if inner is None else (inner[0], str(currency).upper() if currency else inner[1])
    if not isinstance(value, str):
        return None
    match = _MONEY.match(value)
    if match is None:
        return None
    raw = re.sub(r"[ '\u00a0\u202f]", "", match["n"])
    if "," in raw and "." in raw:
        decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
        raw = raw.replace("." if decimal == "," else ",", "").replace(decimal, ".")
    elif raw.count(",") == 1 and len(raw.rsplit(",", 1)[1]) != 3:
        raw = raw.replace(",", ".")
    else:
        raw = raw.replace(",", "")
    try:
        number = float(raw)
    except ValueError:
        return None
    symbol = (match["c1"] or match["c2"] or "").upper()
    return number, _SYMBOL.get(symbol, symbol) or None


def _date(value: Any) -> str | None:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        match = _ISO_DATE.match(value.strip())
        if match:
            return match.group(1)
    return None


def _folded(value: str) -> str:
    return " ".join(value.casefold().split())


def same_value(expected: Any, actual: Any) -> bool:
    """Equal as the site would mean it: money by amount and currency, dates by day, text folded."""

    if isinstance(expected, bool) or isinstance(actual, bool):
        truthy = {"true", "yes", "1", "on"}
        return str(expected).lower() in truthy if isinstance(actual, bool) and actual else \
            (str(expected).lower() not in truthy) == (str(actual).lower() not in truthy)
    left_date, right_date = _date(expected), _date(actual)
    if left_date and right_date:
        return left_date == right_date
    left, right = _money(expected), _money(actual)
    if left is not None and right is not None:
        if left[1] and right[1] and left[1] != right[1]:
            return False
        return abs(left[0] - right[0]) < 0.005
    if isinstance(expected, str) and isinstance(actual, str):
        a, b = _folded(expected), _folded(actual)
        return a == b or (len(a) >= 5 and re.search(rf"(?<![\w.@+-]){re.escape(a)}(?![\w@+-]|\.\w)", b) is not None)
    if isinstance(expected, (list, tuple)):
        items = actual if isinstance(actual, (list, tuple)) else [actual]
        return len(items) == len(expected) and all(any(same_value(e, a) for a in items) for e in expected)
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        return set(expected) == set(actual) and all(same_value(v, actual[k]) for k, v in expected.items())
    return canonical_json(jsonable(expected)) == canonical_json(jsonable(actual))


@dataclass(frozen=True)
class Comparison:
    matched: tuple[str, ...] = ()
    mismatched: tuple[tuple[str, Any, Any], ...] = ()  # name, approved, on the site
    unchecked: tuple[str, ...] = ()

    def describe(self) -> str:
        return "; ".join(f"{name} is {_show(actual)} on the site, {_show(wanted)} was approved"
                         for name, wanted, actual in self.mismatched)


def _show(value: Any) -> str:
    if isinstance(value, Mapping) and "amount" in value:
        return f"{value.get('currency', '')} {value['amount']}".strip()
    return str(jsonable(value))[:80]


def compare_fields(expected: Mapping[str, Any], record: Record, *, skip: frozenset[str] = frozenset()) -> Comparison:
    actual: dict[str, Any] = {}
    for name, value in record.fields.items():
        actual.setdefault(field_name(name), value)
    matched: list[str] = []
    mismatched: list[tuple[str, Any, Any]] = []
    unchecked: list[str] = []
    for name, value in expected.items():
        key = field_name(name)
        if key in skip or value is None:
            continue
        if key not in actual or actual[key] in (None, ""):
            unchecked.append(name)
        elif same_value(value, actual[key]):
            matched.append(name)
        else:
            mismatched.append((name, value, actual[key]))
    return Comparison(tuple(matched), tuple(mismatched), tuple(unchecked))


def target_id(args: Mapping[str, Any], entity: str) -> tuple[str | None, str | None]:
    """The argument naming the record a cancel or update acts on: ``(name, id)``."""

    entity = entity.lower()
    ranked = sorted(args, key=lambda n: (field_name(n) != f"{entity}id", field_name(n) != "id", not field_name(n).endswith("id"), n))
    for name in ranked:
        flat = field_name(name)
        if flat in ("id", f"{entity}id") or (flat.endswith("id") or flat in ("reference", "number")):
            value = args[name]
            if value not in (None, "") and not isinstance(value, (Mapping, list, tuple)):
                return name, str(value)
    return None, None


@dataclass(frozen=True)
class Found:
    kind: Literal["found", "mismatch", "duplicated", "not_found", "ambiguous"]
    record: Record | None = None
    detail: str = ""


def expected_fields(args: Mapping[str, Any], bound: Mapping[str, Any]) -> dict[str, Any]:
    """What the site's record should show: the sent values, then the values it quoted."""

    out = {name: value for name, value in args.items() if value is not None}
    for name, value in bound.items():
        out.setdefault(name, value)
    return out


def find(verb: OperationVerb, expected: Mapping[str, Any], before: frozenset[str] | None, after: Listing, *,
         record_id: str | None = None, accepted: bool = False, target: str | None = None,
         target_name: str | None = None, previous: Mapping[str, Any] | None = None) -> Found:
    """The record that shows the commit, comparing ``after`` with the keys seen ``before``."""

    by_key = {r.key: r for r in after.records}
    if verb in _REMOVES:
        if target is None:  # "cancel_trip()" names no id: the one record the approval card quoted
            quoted = {str(v) for v in expected.values() if isinstance(v, (str, int))} & set(by_key)
            target = next(iter(quoted)) if len(quoted) == 1 else None
        if target is None:
            return Found("ambiguous", detail="no id names the record to check")
        record = by_key.get(target)
        if record is None:
            if after.complete and before is not None and target in before:
                return Found("found", Record(target, {"id": target, "status": "removed"}), "it is gone from the site")
            return Found("ambiguous", detail=f"{target} is not listed; it may never have been")
        status = str(record.fields.get("status", record.fields.get("state", ""))).strip().lower()
        if status in GONE_STATES:
            return Found("found", record, f"the site shows {target} as {status}")
        return Found("not_found", record, f"{target} is still {status or 'listed'}")
    skip = frozenset({field_name(target_name)}) if target_name else frozenset()
    if verb in _CHANGES and target is not None:
        record = by_key.get(target)
        if record is None:
            return Found("ambiguous", detail=f"{target} is not listed")
        comparison = compare_fields(expected, record, skip=skip)
        if comparison.mismatched:
            return Found("mismatch", record, comparison.describe())
        if comparison.matched:
            return Found("found", record)
        # A renewal sends only the id: the accepted send shows as a change to that record.
        if accepted and previous is not None and dict(record.fields) != dict(previous):
            return Found("found", record, "the record changed since the send")
        return Found("ambiguous", record, "the record shows none of the changed fields")
    # Creating: the record the response named, else one that appeared since before the send.
    new = [r for r in after.records if before is not None and r.key not in before]
    compared = [(r, compare_fields(expected, r)) for r in new]
    matching = [(r, c) for r, c in compared if c.matched and not c.mismatched]
    if len(matching) > 1:
        # Twice over, even when the response named one of them.
        keys = ", ".join(r.key for r, _ in matching)
        return Found("duplicated", matching[0][0], f"the site shows it {len(matching)} times ({keys}); check for a duplicate")
    if record_id is not None and record_id in by_key and (before is None or record_id not in before):
        record = by_key[record_id]
        comparison = compare_fields(expected, record)
        return Found("mismatch", record, comparison.describe()) if comparison.mismatched else Found("found", record)
    if before is None:
        return Found("ambiguous", detail="no earlier listing to tell what is new")
    if not new:
        return Found("not_found", detail="no new record")
    if len(matching) == 1:
        return Found("found", matching[0][0])
    related = [(r, c) for r, c in compared if c.matched]
    if len(related) == 1:
        return Found("mismatch", related[0][0], related[0][1].describe())
    if len(new) == 1 and accepted and not compared[0][1].mismatched:
        return Found("found", new[0], "the only new record since the send")
    return Found("ambiguous", detail=f"{len(new)} new records, none clearly this write")
