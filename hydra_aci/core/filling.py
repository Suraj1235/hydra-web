"""Answer fields the plan left empty or filled with the wrong thing, read from what the run already holds.

Why: a plan is written before any value is seen. It can name a field the reply
does not have, or take a message's header for the number its body states. Code
reads what is exact (the one identifier, the sum of the listed figures); else the
quarantined extractor reads the records, and its value is kept only when a record
states it. Nothing is requested again and nothing is written by a model.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .extreme import applies, asked_extreme, rank
from .schema import (ActionSummary, BudgetExhaustedError, Evidence, Observation, Rung, SourceRef, TimedValue,
                      Source, jsonable)
from .spine.context import keep_evidence
from .spine.interfaces import SpineDeps
from .spine.planning import bound_run
from .spine.state import RunState
from .spine.textread import ID_ASKED, IDENTIFIER, SPAN_CHARS, passage, schema_of, stated
from .spine.values import show
from .surfaces.answer import labelled_span, typed_answer

#: A field name that asks for an identifier ("ticket", "booking_reference", "order_no").
_ID_FIELD = frozenset({"ticket", "reference", "ref", "number", "no", "code", "id", "confirmation"})
_TOTAL_FIELD = re.compile(r"(?i)(?:^|_)(?:total|sum)(?:_|$)")
_ASKS_SUM = re.compile(r"(?i)\b(?:their (?:total|sum)\b|in total\b|altogether\b|combined\b|add(?:ed)? (?:them )?up\b|"
                       r"(?:total|sum) of (?:all\b|these\b|those\b|(?:my|the) \w+s\b))")
_TOKEN = re.compile(r"#?[\w./#-]*\d[\w./#-]*")
_DATE = re.compile(r"\d{4}-\d\d(?:-\d\d)?|\d{1,2}[./]\d{1,2}[./]\d{2,4}")
_KINDS = {"number": "number", "integer": "integer", "boolean": "boolean", "string": "string",
          "date": "string", "time": "string"}


@dataclass(frozen=True)
class Record:
    cells: Mapping[str, TimedValue]

    @property
    def text(self) -> str:
        return "\n".join(f"{name}: {show(v.value, full=True)}" for name, v in self.cells.items())


def records_of(state: RunState) -> list[Record]:
    """Every row and record the run read, lists inside a reply spread out; writes' records too."""

    found: list[Record] = []

    def walk(cells: Mapping[str, TimedValue], depth: int) -> None:
        flat: dict[str, TimedValue] = {}
        for name, cell in cells.items():
            value = jsonable(cell.value)
            if depth < 3 and isinstance(value, Mapping):
                walk({str(k): cell.evolve(value=v, name=str(k)) for k, v in value.items()}, depth + 1)
            elif depth < 3 and isinstance(value, list) and value and all(isinstance(v, Mapping) for v in value):
                for i, item in enumerate(value):
                    walk({str(k): cell.evolve(value=v, name=f"{name}[{i}].{k}") for k, v in item.items()}, depth + 1)
            elif value not in (None, "", [], {}):
                flat[name] = cell
        if flat:
            found.append(Record(flat))

    seen: set[int] = set()
    for result in state.env.values():
        for row in [result.values, *result.rows]:
            if row and id(row) not in seen:
                seen.add(id(row))
                walk(row, 0)
    return found


def _number(value: Any) -> float | None:
    if isinstance(value, Mapping):
        value = value.get("amount")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def columns(values: Sequence[TimedValue]) -> dict[str, list[float]]:
    """The numeric columns of the listed rows the values came from."""

    found: dict[str, dict[str, float]] = {}
    for value in values:
        cells: list[tuple[str, Any]] = [(value.name or "", jsonable(value.value))]
        if isinstance(cells[0][1], list):
            cells = [(f"{value.name}[{i}].{k}", v) for i, item in enumerate(cells[0][1])
                     if isinstance(item, Mapping) for k, v in item.items()]
        for name, cell in cells:
            if "[" in name and "." in name and (number := _number(cell)) is not None:
                row, column = name.rsplit(".", 1)
                found.setdefault(column, {})[row] = number
    return {column: list(rows.values()) for column, rows in found.items()}


def _sums_asked(goal: str, fields: Sequence[tuple[str, str]]) -> bool:
    return any(kind == "array" for _, kind in fields) or _ASKS_SUM.search(goal) is not None


def part_for_total(goal: str, fields: Sequence[tuple[str, str]], values: Sequence[TimedValue],
                   text: str) -> list[str]:
    """Total fields answered with one of the listed figures instead of their sum."""

    if not _sums_asked(goal, fields):
        return []
    listed = {c: f for c, f in columns(values).items() if len(f) > 1 and not _TOTAL_FIELD.search(c)}
    wrong = []
    for name, kind in fields:
        if not _TOTAL_FIELD.search(name) or kind not in ("number", "integer", "string"):
            continue
        got = typed_answer(values, {"properties": {name: {"type": "number"}}}, text).get(name)
        if got is None or any(abs(sum(f) - got) < 0.005 for f in listed.values()):
            continue
        if any(abs(v - got) < 0.005 for f in listed.values() for v in f):
            wrong.append(name)
    return wrong


def _asked_identifier(goal: str, name: str) -> bool:
    words = set(re.split(r"[^a-z]+", name.lower())) & _ID_FIELD
    return bool(words) and ID_ASKED.search(goal) is not None


def _identifier(value: Any) -> bool:
    text = str(value).strip()
    return _TOKEN.fullmatch(text) is not None and _DATE.fullmatch(text) is None


def _identifiers(records: Sequence[Record]) -> dict[str, tuple[Record, TimedValue]]:
    out: dict[str, tuple[Record, TimedValue]] = {}
    for record in records:
        for cell in record.cells.values():
            for found in IDENTIFIER.findall(show(cell.value, full=True)):
                if not _DATE.fullmatch(found):
                    out.setdefault(found, (record, cell))
    return out


def _source(records: Sequence[Record], value: Any) -> tuple[Record, TimedValue] | None:
    for record in records:
        for cell in record.cells.values():
            if cell.value == value or stated(value, show(cell.value, full=True)):
                return record, cell
    return None


def _ranked(state: RunState, name: str) -> list[Record] | None:
    """For a field or goal asking an extreme over the one list read: the row code finds, or no row when
    it cannot tell; None when nothing of the kind is asked."""

    lists = [r.rows for r in state.env.values() if len(r.rows) > 1]
    extreme = asked_extreme(name, None, state.goal)
    if extreme is None or len(lists) != 1 or not applies(extreme, name, None, lists[0]):
        return None
    found = rank(extreme, state.goal, "", lists[0])
    return [Record(lists[0][found.rows[0]])] if found.sure and len(found.rows) == 1 else []


def _wanted(state: RunState, values: Sequence[TimedValue]) -> list[tuple[str, str]]:
    """The fields to answer; without any, an identifier the goal asks for and the answer does not hold."""

    if state.options.answer_fields:
        return [(n, _KINDS[t]) for n, t in state.options.answer_fields if t in _KINDS]
    asked = ID_ASKED.search(state.goal)
    if asked is None or any(IDENTIFIER.search(show(v.value, full=True)) for v in values):
        return []
    return [("_".join(w.lower() for w in re.findall(r"[A-Za-z]+", asked.group())[-2:]), "string")]


def relabel(text: str, name: str, value: Any, values: Sequence[TimedValue]) -> str:
    """``text`` with ``name=`` now saying ``value``: in place of what it said, else at the end."""

    gap = re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}\s*[=:]\s*\(not available\)", text)
    at = gap.span() if gap else labelled_span(text, name, values)
    label = f"{name}={show(value)}"
    return f"{text[:at[0]]}{label}{text[at[1]:]}" if at else f"{text}; {label}" if text else label


async def complete_answer(deps: SpineDeps, state: RunState, text: str, apart: str,
                          values: list[TimedValue]) -> tuple[str, str, list[TimedValue]]:
    """The text (and its grounding form) and values with each missing or wrong field read from the records."""

    for read in await _read_fields(deps, state, text, values):
        name = read.name or ""
        # the plan named a field no result had: it is answered now
        written = re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}\s*[=:]\s*\{{([^{{}}]*)\}}", state.answer_template or "")
        if written:
            state.dropped = [d for d in state.dropped if d != f"the answer is missing {written[1]}"]
        apart = relabel(apart, name, read.value, values) if apart else apart
        text = relabel(text, name, read.value, values)
        values = [read, *values]
    return text, apart, values


async def _read_fields(deps: SpineDeps, state: RunState, text: str,
                       values: Sequence[TimedValue]) -> list[TimedValue]:
    """A value for each missing or wrong field, where the records state one, named as the field."""

    fields = _wanted(state, values)
    records = records_of(state) if fields else []
    if not records:
        return []
    schema = {"properties": {n: {"type": t} for n, t in fields}}
    current = typed_answer(values, schema, text) if state.options.answer_fields else {}
    totals = set(part_for_total(state.goal, list(state.options.answer_fields), values, text))
    bad = [(n, t) for n, t in fields if n not in current or n in totals
           or (t == "string" and _asked_identifier(state.goal, n) and not _identifier(current[n]))]
    added: list[TimedValue] = []
    anchor: Record | None = None  # the record that answers one field answers the others about the same thing
    identifiers = _identifiers(records)
    bad.sort(key=lambda f: not _asked_identifier(state.goal, f[0]))
    for name, kind in bad:
        found: tuple[Any, TimedValue] | None = None
        summable = name in totals or (kind in ("number", "integer") and _TOTAL_FIELD.search(name) is not None
                                      and _sums_asked(state.goal, list(state.options.answer_fields)))
        if summable:
            figures = [f for c, f in columns(values).items() if len(f) > 1 and not _TOTAL_FIELD.search(c)]
            if len(figures) == 1:
                summed = round(sum(figures[0]), 2)
                found = (int(summed) if summed == int(summed) else summed), await _computed(
                    deps, state, values, figures[0], summed)
        elif kind == "string" and _asked_identifier(state.goal, name) and len(identifiers) == 1:
            value, (anchor, cell) = next(iter(identifiers.items()))
            found = value, cell
        if found is None and not summable and not _read_again(deps, state):
            ranked = _ranked(state, name)
            if ranked is not None and not ranked:
                continue  # an extreme over rows that code cannot compute is not left to the model
            if ranked:
                anchor = ranked[0]
            span = anchor.text if anchor else "\n\n".join(r.text for r in records)
            # all of it when it fits: a passage picked by the goal's words can drop the row that was asked about
            value = await _ask(deps, state, span if len(span) <= SPAN_CHARS else passage(span, state.goal), kind, name)
            if value is not None and stated(value, span):
                if isinstance(value, bool):
                    source = anchor or records[0]
                    found = value, next(iter(source.cells.values()))
                elif (at := _source([anchor] if anchor else records, value)) is not None:
                    anchor, found = anchor or at[0], (value, at[1])
        if found is None:
            continue
        added.append(found[1].evolve(value=found[0], name=name))
    return added


def _read_again(deps: SpineDeps, state: RunState) -> bool:
    """Whether asking the model here adds nothing: the values came only from pages compiled as tables and lists,
    and the step-by-step agent reads those pages anyway (a field left empty sends the run to it, a filled one
    is checked there). Text a site serves as data (a feed, a file, an interface) is still asked of the model."""

    if deps.takeover is None or deps.browser is None or state.site is None or state.from_routine or state.dry_run \
            or not getattr(deps.model, "supports_steps", False):
        return False
    read = [state.commands.get(r.capability or "") for r in state.env.values() if r.capability]
    return bool(read) and all(c is not None and c.source is Source.DOM for c in read)


async def _computed(deps: SpineDeps, state: RunState, values: Sequence[TimedValue], figures: Sequence[float],
                    summed: float) -> TimedValue:
    listed = [v for v in values if "[" in (v.name or "")] or list(values)
    record = Evidence(
        id=deps.ids.new_id("ev"), node=state.root, step=state.next_step(), at=deps.clock.now(),
        read_at=min(v.read_at for v in listed), rung=Rung.L1,
        action=ActionSummary(verb="compute", description=f"sum of {len(figures)} listed figures"),
        observed=Observation(kind="value", value={"total": summed, "figures": list(figures)}), source=SourceRef())
    await keep_evidence(deps, state, (record,))
    return listed[0].evolve(value=summed, name="total", read_at=record.read_at, evidence=record.id)


async def _ask(deps: SpineDeps, state: RunState, span: str, kind: str, name: str) -> Any:
    """One quarantined call for one field, counted like every other reading."""

    extractor = deps.extractor
    if extractor is None:
        return None
    state.extracts += 1
    bound_run(state)
    try:
        state.meter.charge_model_call("extract", step=f"answer:{name}")
    except BudgetExhaustedError:
        return None
    question = f"{name.replace('_', ' ')}, for the question: {' '.join(state.goal.split())}"
    with_usage = getattr(extractor, "extract_with_usage", None)
    if with_usage is None:
        return await extractor.extract(span, schema_of(kind), name=question)
    value, usage = await with_usage(span, schema_of(kind), name=question)
    state.add_usage(usage)
    return value
