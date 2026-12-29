"""Answers whose values are bound from evidence, never written by the model (§17.1).

``done`` takes a template; each placeholder is filled from the typed value it
names and keeps that value's record. A placeholder no step produced stays
unfilled and the run is partial (§17.1.4). Prose is written over typed facts,
grounded sentence by sentence, and a paragraph that no longer reads is rewritten
once over the same facts, then dropped (§17.2.3).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..ports import Fact, Grounder, Grounding, ModelProvider, Sentence, WriteRequest
from ..schema import AnswerTemplate, Evidence, GoalRef, GoalValue, TimedValue, VarRef, jsonable, template_refs
from .grounding import is_dump

__all__ = ["Composed", "Filled", "compose", "fill_answer", "format_value"]

_PIECE = re.compile(r"\{\{|\}\}|\{[^{}]*\}")
_BACK_REFERENCE = re.compile(r"^\s*(?:however|this|these|that|those|it|its|they|their|also|both|which|such|"
                             r"therefore|so|but|so,|as a result)\b", re.I)


@dataclass(frozen=True)
class Filled:
    text: str
    values: tuple[TimedValue, ...] = ()
    missing: tuple[str, ...] = ()


def format_value(value: Any) -> str:
    if isinstance(value, Mapping) and "amount" in value:
        amount = value["amount"]
        shown = f"{amount:,.2f}" if isinstance(amount, (int, float)) else str(amount)
        return f"{value.get('currency', '')} {shown}".strip()
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.2f}".rstrip("0").rstrip(".")
    if isinstance(value, Mapping):
        return "; ".join(f"{k}: {format_value(v)}" for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return ", ".join(format_value(v) for v in value)
    return str(value)


def _step(found: Any, part: str | int) -> Any:
    if isinstance(found, TimedValue):  # into a structured value: the same record holds the part
        inner = found.value
        sub = inner.get(part) if isinstance(inner, Mapping) else None
        if sub is None and isinstance(inner, (list, tuple)) and isinstance(part, int) and part < len(inner):
            sub = inner[part]
        return None if sub is None else found.evolve(value=sub, name=f"{found.name}.{part}" if found.name else str(part))
    if isinstance(found, Mapping):
        if part in found:
            return found[part]
        hits = [v for k, v in found.items() if isinstance(part, str) and str(k).endswith("." + part)]
        return hits[0] if len(hits) == 1 else None
    if isinstance(found, Sequence) and not isinstance(found, str) and isinstance(part, int):
        return found[part] if 0 <= part < len(found) else None
    return None


def fill_answer(template: AnswerTemplate, bindings: Mapping[str, Any],
                goal_inputs: Mapping[str, Any] | None = None) -> Filled:
    """Fill ``{name.path}`` from the plan's bindings; only values that carry evidence count."""

    inputs = goal_inputs or {}
    out: list[str] = []
    values: list[TimedValue] = []
    missing: list[str] = []
    last = 0
    for match in _PIECE.finditer(template.text):
        out.append(template.text[last:match.start()])
        last = match.end()
        piece = match.group()
        if piece in ("{{", "}}"):
            out.append(piece[0])
            continue
        (ref,) = template_refs(piece)
        label = piece[1:-1]
        found: Any = None
        if isinstance(ref, GoalRef):
            found = inputs.get(ref.key)
            if found is not None:  # the person's own words need no record
                out.append(format_value(jsonable(found.value if isinstance(found, GoalValue) else found)))
                continue
        elif isinstance(ref, VarRef):
            found = bindings.get(ref.name)
            for part in ref.path:
                found = _step(found, part) if found is not None else None
        if isinstance(found, TimedValue):
            values.append(found)
            out.append(format_value(jsonable(found.value)))
        elif isinstance(found, GoalValue):
            out.append(format_value(jsonable(found.value)))
        else:
            missing.append(label)
            out.append(f"[not found: {label}]")
    out.append(template.text[last:])
    return Filled("".join(out), tuple(values), tuple(missing))


@dataclass(frozen=True)
class Composed:
    text: str
    sentences: tuple[Sentence, ...] = ()
    removed: tuple[tuple[Sentence, str], ...] = ()
    dropped: tuple[str, ...] = ()  # what the answer no longer covers
    extract: str | None = None  # a dumped answer is returned as an extract instead


def _paragraphs(sentences: Sequence[Sentence]) -> list[list[Sentence]]:
    out: list[list[Sentence]] = [[]]
    for sentence in sentences:
        if out[-1] and (sentence.text.startswith("\n") or out[-1][-1].text.endswith("\n\n")):
            out.append([])
        out[-1].append(sentence)
    return [p for p in out if p]


def _reads_on(paragraph: Sequence[Sentence], grounding: Grounding) -> bool:
    if not grounding.kept:
        return False
    gone = {id(s) for s, _ in grounding.removed}
    after_gap = False
    for sentence in paragraph:
        if id(sentence) in gone:
            after_gap = True
        elif after_gap:
            if _BACK_REFERENCE.match(sentence.text):
                return False  # it refers to what was removed
            after_gap = False
    return True


async def compose(facts: Sequence[Fact], evidence: Mapping[str, Evidence], provider: ModelProvider,
                  grounder: Grounder, *, instruction: str, shape: str = "text") -> Composed:
    """Prose over typed facts, grounded; one rewrite per broken paragraph, then it is left out."""

    reply = await provider.write(WriteRequest(instruction=instruction, facts=tuple(facts), shape=shape))
    kept: list[list[Sentence]] = []
    removed: list[tuple[Sentence, str]] = []
    dropped: list[str] = []
    for number, paragraph in enumerate(_paragraphs(reply.sentences), 1):
        grounding = grounder.ground(paragraph, evidence)
        removed += grounding.removed
        if not grounding.removed or _reads_on(paragraph, grounding):
            kept.append(list(grounding.kept))
            continue
        why = "; ".join(reason for _, reason in grounding.removed)
        again = await provider.write(WriteRequest(
            instruction=f"{instruction}\nRewrite one paragraph using only these facts. It failed because: {why}",
            facts=tuple(facts), shape=shape))
        second = grounder.ground(again.sentences, evidence)
        removed += second.removed
        if second.removed or not second.kept:
            dropped.append(f"paragraph {number} (its facts could not be confirmed)")
            continue
        kept.append(list(second.kept))
    text = "\n\n".join(" ".join(s.text.strip() for s in paragraph) for paragraph in kept if paragraph)
    if is_dump(text, evidence):
        return Composed("", (), tuple(removed), tuple(dropped + ["the answer mostly copied page text"]), extract=text)
    return Composed(text, tuple(s for p in kept for s in p), tuple(removed), tuple(dropped))
