"""Typed values between steps: results, argument binding, predicates, answer templates.

Why: values pass between nodes as typed values with evidence ids, never as page
text for a model to carry (SPN-03). The binding keeps each value's true source,
so the safety policy sees "came from a page" or "chosen by the model" and not
"the person said it"; a value nobody gave is never invented.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from ..ports import BoundArg, Snapshot
from ..schema import (ArgValue, Caller, Capability, GoalRef, LiteralValue, Param, Predicate, SecretRef, SourcePolicy,
                      TimedValue, VarRef, canonical_json, jsonable, template_refs)

_PLACEHOLDER = re.compile(r"\{\{|\}\}|\{([^{}]*)\}")
_PATH = re.compile(r"\.([A-Za-z_]\w*)|\[(\d+)\]")
_NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*(?![\w])")
_ISO = re.compile(r"^\d{4}-\d\d-\d\d|^\d\d:\d\d")
_ROW_NAMES = ("items", "rows", "results")


@dataclass
class Result:
    """What one step bound: named values and/or a list of rows, each value with evidence."""

    values: dict[str, TimedValue] = field(default_factory=dict)
    rows: list[dict[str, TimedValue]] = field(default_factory=list)
    capability: str | None = None
    args: dict[str, BoundArg] = field(default_factory=dict)  # to read it again at return
    chosen_by_model: bool = False
    primary: str | None = None  # the value the bare reference stands for, when one was read out of the record
    aliases: dict[str, TimedValue] = field(default_factory=dict)  # other names a plan calls a write's record by
    data: Any = None  # a tool's whole structured result

    @property
    def empty(self) -> bool:
        return not self.values and not self.rows

    def timed(self) -> list[TimedValue]:
        return [*self.values.values(), *(v for row in self.rows for v in row.values())]


class Unbound(LookupError):
    """A reference to a value no step produced."""


Cell = TimedValue | dict[str, TimedValue] | list[dict[str, TimedValue]]


def _into(value: TimedValue, path: Sequence[int | str]) -> TimedValue:
    for segment in path:
        inner = value.value
        if isinstance(segment, int) and isinstance(inner, Sequence) and not isinstance(inner, str):
            if not 0 <= segment < len(inner):
                raise Unbound(f"[{segment}]")
            value = value.evolve(value=inner[segment], name=f"{value.name or ''}[{segment}]")
        elif isinstance(segment, str) and isinstance(inner, Mapping) and segment in inner:
            value = value.evolve(value=inner[segment], name=segment)
        else:
            raise Unbound(str(segment))
    return value


def _row(row: dict[str, TimedValue], path: Sequence[int | str]) -> Cell:
    if not path:
        return row
    head, rest = path[0], path[1:]
    if not isinstance(head, str) or head not in row:
        raise Unbound(str(head))
    return _into(row[head], rest)


def rows_name(rows: Sequence[Mapping[str, TimedValue]]) -> str | None:
    """The list's own name in the response: the executor names each cell ``books[0].title``."""

    first = next(iter(rows[0].values()), None) if rows else None
    name = (first.name or "") if first is not None else ""
    return name.split("[", 1)[0] or None if "[" in name else None


def lookup(result: Result, path: Sequence[int | str]) -> Cell:
    """``r1``, ``r1.price``, ``r2[0].id`` or ``r1.items[0]`` inside one result."""

    if not path:
        if result.primary in result.values:
            return result.values[result.primary]
        if result.rows or not result.values:
            return result.rows
        return result.values
    head, rest = path[0], path[1:]
    if head in _ROW_NAMES and head not in result.values and result.values and not result.rows and rest[:1] == (0,):
        return lookup(result, rest[1:])  # "r2.items[0].id" of the one record r2 already is
    if isinstance(head, int):
        if not 0 <= head < len(result.rows):
            raise Unbound(f"[{head}]")
        return _row(result.rows[head], rest)
    if head in result.values:
        return _into(result.values[head], rest)
    if result.rows and (head in _ROW_NAMES or head == rows_name(result.rows)):
        return lookup(Result(rows=result.rows), rest) if rest else result.rows
    if len(result.rows) == 1:
        return _row(result.rows[0], path)
    if head in result.aliases:
        return _into(result.aliases[head], rest)
    raise Unbound(head)


def resolve(ref: VarRef, env: Mapping[str, Result]) -> Cell:
    result = env.get(ref.name)
    if result is None:
        raise Unbound(ref.name)
    try:
        return lookup(result, ref.path)
    except Unbound as missing:
        raise Unbound(f"{ref.name}: {missing}") from None


def plain(cell: Cell) -> Any:
    if isinstance(cell, TimedValue):
        return jsonable(cell.value)
    if isinstance(cell, dict):
        return {name: jsonable(v.value) for name, v in cell.items()}
    return [plain(row) for row in cell]


def evidence_of(cell: Cell) -> str | None:
    if isinstance(cell, TimedValue):
        return cell.evidence
    values = list(cell.values()) if isinstance(cell, dict) else [v for row in cell for v in row.values()]
    return values[0].evidence if values else None


def goal_value(inputs: Mapping[str, Any], key: str) -> Any:
    names = list(inputs)
    if key in names:
        return inputs[key]
    head, _, tail = key.partition(".")
    if head in names and tail:
        value = inputs[head]
        for part in tail.split("."):
            if not isinstance(value, Mapping) or part not in value:
                raise Unbound(f"goal.{key}")
            value = value[part]
        return value
    raise Unbound(f"goal.{key}")


def bind_args(args: Mapping[str, ArgValue], *, env: Mapping[str, Result], inputs: Mapping[str, Any],
              asked_by: Caller, capability: Capability | None = None) -> dict[str, BoundArg]:
    """Each argument with its true source; a caller's goal values are the caller's, not the person's."""

    policies = {p.name: p.source_policy for p in capability.params} if capability else {}
    params = {p.name: p for p in capability.params} if capability else {}
    goal = SourcePolicy.CALLER if asked_by.outside else SourcePolicy.GOAL
    bound: dict[str, BoundArg] = {}
    for name, arg in args.items():
        if isinstance(arg, GoalRef):
            value = jsonable(goal_value(inputs, arg.key))
            bound[name] = BoundArg(value=_as_option(params.get(name), arg.key, value, inputs), source=goal)
        elif isinstance(arg, VarRef):
            cell = resolve(arg, env)
            source = env[arg.name]
            policy = SourcePolicy.MODEL_CHOICE if source.chosen_by_model else SourcePolicy.PAGE_OPTION
            bound[name] = BoundArg(value=plain(cell), source=policy, evidence=evidence_of(cell))
        elif isinstance(arg, SecretRef):
            bound[name] = BoundArg(value=None, source=SourcePolicy.PERSON_SAVED, handle=arg.handle)
        elif isinstance(arg, LiteralValue):
            if arg.policy is None:
                raise Unbound(f"{name}: a written value with no source")
            traced = goal if arg.policy is SourcePolicy.GOAL else arg.policy
            if traced is SourcePolicy.PERSON_SAVED and name in policies:
                traced = policies[name]
            value = jsonable(arg.value)
            evidence = None
            if traced is SourcePolicy.MODEL_CHOICE and isinstance(value, str) and _composes(value):
                value, evidence = _composed(name, value, env, inputs)
            bound[name] = BoundArg(value=value, source=traced, evidence=evidence)
        else:
            raise Unbound(f"{name}: not a plan value")
    return bound


def _composes(text: str) -> bool:
    """A text with ``{result.field}`` parts; braces that are not references stay as written."""

    try:
        return bool(template_refs(text))
    except ValueError:
        return False


_ADDED = re.compile(r"\{[A-Za-z_][\w.\[\]]*\}(?:\s*\+\s*\{[A-Za-z_][\w.\[\]]*\})+")


def _added(text: str, env: Mapping[str, Result], inputs: Mapping[str, Any]) -> str:
    """``{a} + {b}`` of two figures, added in code: the text is to carry the total, not the sum's terms."""

    def add(match: re.Match[str]) -> str:
        parts = [fill_template(part, env, inputs, "").values for part in re.findall(r"\{[^{}]+\}", match[0])]
        figures = [p[0].value for p in parts if len(p) == 1 and isinstance(p[0].value, (int, float))]
        if len(figures) != len(parts):
            return match[0]
        total = round(sum(figures), 6)
        return str(int(total) if total == int(total) else total)

    return _ADDED.sub(add, text)


def _composed(name: str, text: str, env: Mapping[str, Result], inputs: Mapping[str, Any]) -> tuple[str, str | None]:
    """The text with its parts filled from results. Nothing half-filled is ever sent."""

    filled = fill_template(_added(text, env, inputs), env, inputs, "", full=True)
    if filled.missing:
        raise Unbound(f"{name}: no value for {', '.join(filled.missing)}")
    return filled.text, filled.values[0].evidence if filled.values else None


def _as_option(param: Param | None, key: str, value: Any, inputs: Mapping[str, Any]) -> Any:
    """The site's own option for a goal value said in other words.

    The plan check accepts ``goal.sort`` for a list of options, but the goal says
    "price" where the site lists "-price" ("most expensive first").
    """

    candidates = getattr(inputs, "candidates", None)  # GoalFacts; a restored plain mapping keeps the value
    options = param.ty.get("enum") if param is not None else None
    if candidates is None or not options or value in options:
        return value
    return next((c.value for c in candidates(param) if c.key == key), value)


# --- predicates --------------------------------------------------------------


def _money(value: Any) -> tuple[float, str | None] | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value), None
    if isinstance(value, Mapping) and "amount" in value:
        amount = _money(value["amount"])
        return (amount[0], value.get("currency")) if amount else None
    if isinstance(value, str):
        try:
            return float(value.replace(",", "")), None
        except ValueError:
            return None
    return None


def _compare(op: str, left: Any, right: Any) -> bool | None:
    if op == "contains":
        if isinstance(left, str) and isinstance(right, str):
            return right.casefold() in left.casefold()
        if isinstance(left, (list, tuple)):
            return any(_compare("eq", item, right) for item in left)
        return right in left if isinstance(left, Mapping) else None
    a, b = _money(left), _money(right)
    if a is not None and b is not None:
        if a[1] and b[1] and a[1] != b[1]:
            return None  # two currencies: not comparable without a rate
        pairs = {"eq": a[0] == b[0], "ne": a[0] != b[0], "lt": a[0] < b[0], "le": a[0] <= b[0],
                 "gt": a[0] > b[0], "ge": a[0] >= b[0]}
        return pairs[op]
    if isinstance(left, str) and isinstance(right, str):
        if op in ("eq", "ne"):
            same = left.strip().casefold() == right.strip().casefold()
            return same if op == "eq" else not same
        if _ISO.match(left) and _ISO.match(right):
            return {"lt": left < right, "le": left <= right, "gt": left > right, "ge": left >= right}[op]
        return None
    if op in ("eq", "ne"):
        same = canonical_json(jsonable(left)) == canonical_json(jsonable(right))
        return same if op == "eq" else not same
    return None


def _operand(value: ArgValue | None, env: Mapping[str, Result], inputs: Mapping[str, Any]) -> tuple[bool, Any]:
    try:
        if isinstance(value, VarRef):
            return True, plain(resolve(value, env))
        if isinstance(value, GoalRef):
            return True, goal_value(inputs, value.key)
        if isinstance(value, LiteralValue):
            return True, jsonable(value.value)
    except Unbound:
        return False, None
    return False, None


def evaluate(predicate: Predicate, env: Mapping[str, Result], inputs: Mapping[str, Any]) -> bool | None:
    """True, False, or None when it cannot be told (never guessed)."""

    if predicate.op in ("and", "or", "not"):
        parts = [evaluate(c, env, inputs) for c in predicate.clauses]
        if predicate.op == "not":
            return None if parts[0] is None else not parts[0]
        if predicate.op == "and":
            return False if False in parts else (None if None in parts else True)
        return True if True in parts else (None if None in parts else False)
    if predicate.op in ("empty", "not_empty"):
        if isinstance(predicate.left, VarRef) and predicate.left.name in env:
            try:
                value = plain(resolve(predicate.left, env))
            except Unbound:
                value = None
        else:
            found, value = _operand(predicate.left, env, inputs)
            if not found:
                return None
        empty = value in (None, "", [], {})
        return empty if predicate.op == "empty" else not empty
    left_ok, left = _operand(predicate.left, env, inputs)
    right_ok, right = _operand(predicate.right, env, inputs)
    if not (left_ok and right_ok):
        return None
    return _compare(predicate.op, left, right)


_RELATIONS: Final = {"eq": "equals", "ne": "differs from", "lt": "is less than", "le": "is at most",
                     "gt": "is more than", "ge": "is at least", "contains": "contains"}


def describe_condition(predicate: Predicate, env: Mapping[str, Result],
                       inputs: Mapping[str, Any]) -> tuple[str, str]:
    """A condition in the person's words, and the values it was checked against."""

    seen: dict[str, str] = {}

    def term(value: ArgValue | None) -> str:
        if isinstance(value, LiteralValue):
            return show(value.value)
        if isinstance(value, VarRef):
            name = next((p for p in reversed(value.path) if isinstance(p, str)), value.name)
        else:
            name = str(getattr(value, "key", getattr(value, "name", "?")))
        name = name.replace("_", " ")
        found, actual = _operand(value, env, inputs)
        if found:
            seen.setdefault(name, f"{name} was {show(actual)}")
        return name

    def words(part: Predicate) -> str:
        if part.op in ("and", "or"):
            return f" {part.op} ".join(words(c) for c in part.clauses)
        if part.op == "not":
            return f"not ({words(part.clauses[0])})"
        if part.op in ("empty", "not_empty"):
            return f"{term(part.left)} is {'empty' if part.op == 'empty' else 'not empty'}"
        return f"{term(part.left)} {_RELATIONS[part.op]} {term(part.right)}"

    said = words(predicate)
    return said, ", ".join(seen.values())


# --- answer templates ----------------------------------------------------------


@dataclass
class Filled:
    text: str
    values: list[TimedValue] = field(default_factory=list)  # site facts the answer states
    missing: list[str] = field(default_factory=list)
    invented: list[str] = field(default_factory=list)  # numbers written by the model, not the goal
    apart: str = ""  # ``text`` with values of different records set apart, for grounding
    said: list[tuple[str, Any]] = field(default_factory=list)  # the person's own values the answer states
    origins: dict[str, str] = field(default_factory=dict)  # a value's name in the answer -> as it was read


def show(value: Any, *, full: bool = False) -> str:
    """A value as a reader sees it; ``full`` writes every row, for text that is sent or saved."""

    value = jsonable(value)
    if isinstance(value, Mapping):
        if len(value) == 1 and (key := next(iter(value))) and (key in ("value", "count", "item")
                                                                or key.startswith("total_")):
            return show(value[key], full=full)
        if "amount" in value:
            return f"{value.get('currency') or ''} {value['amount']}".strip()
        return ", ".join(f"{k} {show(v, full=full)}" for k, v in value.items())
    if isinstance(value, list):
        if len(value) <= 10 or full:
            return "; ".join(show(v, full=full) for v in value)
        return f"{len(value)} results"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return "" if value is None else str(value)


def _values_in(cell: Cell) -> list[TimedValue]:
    if isinstance(cell, TimedValue):
        return [cell]
    if isinstance(cell, dict):
        return list(cell.values())
    return [v for row in cell for v in row.values()]


def fill_template(text: str, env: Mapping[str, Result], inputs: Mapping[str, Any], goal: str,
                  *, full: bool = False) -> Filled:
    """Fill ``done``'s answer from bound values only; a literal number the goal did not state is invented."""

    filled = Filled("")
    out: list[str] = []
    last = 0
    previous = ""  # the variable of the placeholder just before
    joins: list[int] = []  # where values of two records meet with only a space between them
    for match in _PLACEHOLDER.finditer(text):
        literal = text[last:match.start()]
        current = re.match(r"[A-Za-z_]\w*", match.group(1) or "")
        if literal and not literal.strip() and previous and current and current.group() != previous:
            joins.append(len(out))
        out.append(literal)
        previous = current.group() if current else ""
        filled.invented += [n for n in _NUMBER.findall(literal) if n not in goal]
        last = match.end()
        if match.group() in ("{{", "}}"):
            out.append(match.group()[0])
            continue
        inner = match.group(1)
        name = re.match(r"[A-Za-z_]\w*", inner or "")
        if not name:
            filled.missing.append(inner or "")
            continue
        path = tuple(int(i) if i else n for n, i in _PATH.findall(inner[name.end():]))
        try:
            if name.group() == "goal" and path and isinstance(path[0], str):
                key = ".".join(map(str, path))
                value = goal_value(inputs, key)
                filled.said.append((key, value))
                out.append(show(value))
                continue
            cell = resolve(VarRef(name=name.group(), path=path), env)
        except Unbound:
            filled.missing.append(inner)
            out.append("(not available)")
            continue
        out.append(show(plain(cell), full=full))
        for value in _values_in(cell):
            label = inner if isinstance(cell, TimedValue) else f"{inner}.{value.name or ''}"
            filled.values.append(value.evolve(name=label))
            filled.origins[label] = value.name or label
    tail = text[last:]
    out.append(tail)
    filled.invented += [n for n in _NUMBER.findall(tail) if n not in goal]
    filled.text = "".join(out)
    filled.apart = "".join("; " if i in joins else part for i, part in enumerate(out))
    return filled


# --- digests -----------------------------------------------------------------


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(jsonable(value))).hexdigest()[:16]


def page_digest(snapshot: Snapshot) -> str:
    """What "the page changed" means: address, state, controls, their values and the visible text."""

    return digest([snapshot.url, snapshot.state.value,
                   [[e.descriptor.role, e.descriptor.name, e.value, e.enabled] for e in snapshot.elements],
                   hashlib.sha256(_unreffed(snapshot.text).encode()).hexdigest()])


_ELEMENT_REF = re.compile(r"\[e\d+\]")


def _unreffed(text: str) -> str:
    """Element refs are renumbered on every snapshot; an unchanged page must digest the same."""

    return _ELEMENT_REF.sub("", text)


_NUMBERS = re.compile(r"\d+(?:[.,:]\d+)*")


def numberless(text: str | None) -> str:
    return _NUMBERS.sub("0", text or "")


def page_shape(snapshot: Snapshot) -> str:
    """:func:`page_digest` without the page's numbers: a clock or a counter does not make a new page.

    Field values keep their numbers: they are what the person or the run put there.
    """

    return digest([snapshot.url, snapshot.state.value,
                   [[e.descriptor.role, numberless(e.descriptor.name), e.value, e.enabled] for e in snapshot.elements],
                   numberless(_unreffed(snapshot.text))])
