"""GBNF grammars of the plan language and of repair replies (llama.cpp and compatible).

Why: names and argument types fixed by the grammar cannot be wrong, which helps
small models (arXiv 2610.35328 reports up to 17 points from enum and type
constraints). Values still come only from the goal or results; the plan check
decides that. Output is bounded: at most :data:`MAX_STATEMENTS` statements.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from ..schema import Capability, Param
from .shapes import deref, types_of

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,31}")
MAX_STATEMENTS = 20  # a long goal (buy at two shops, then note it) needs a dozen
MAX_BLOCK = 4


def _literal(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _value_rule(param: Param, has_goal: bool) -> str:
    ty = param.ty
    # A bare name is only a list; any other value from a result needs a field or index,
    # so free text cannot be written as an identifier.
    ref = "ref" if types_of(ty) == {"array"} else "path"
    refs = f"{ref} | goalref" if has_goal else ref
    options = ty.get("enum")
    if options:
        quoted = " | ".join(f"{_literal(json.dumps(str(o), ensure_ascii=False))} | {_literal(str(o))}"
                            for o in options)
        return f"({quoted} | {refs})"
    if ty.get("format") == "date":
        return f"(date | {refs})"
    if ty.get("format") == "time":
        return f"(time | {refs})"
    kinds = types_of(ty)
    if kinds == {"integer"}:
        return f"(integer | {refs})"
    if kinds == {"number"}:
        return f"(number | {refs})"
    if kinds == {"boolean"}:
        return f'("true" | "false" | {refs})'
    return f"(string | {refs})"


def _call_rule(capability: Capability, has_goal: bool) -> str:
    """``name(required..., optional...)``; each argument at most once, in the listed order."""

    required = [p for p in capability.params if p.required]
    optional = [p for p in capability.params if not p.required]
    parts = [_literal(f"{capability.name}(")]
    for index, param in enumerate(required):
        prefix = f"{param.name}=" if index == 0 else f", {param.name}="
        parts.append(f"{_literal(prefix)} {_value_rule(param, has_goal)}")

    def one(param: Param, separator: str) -> str:
        return f"{_literal(f'{separator}{param.name}=')} {_value_rule(param, has_goal)}"

    if optional and required:
        parts.extend(f"({one(p, ', ')})?" for p in optional)
    elif optional:  # whichever comes first has no comma
        starts = [" ".join([one(first, ""), *(f"({one(p, ', ')})?" for p in optional[index + 1:])])
                  for index, first in enumerate(optional)]
        parts.append(f"({' | '.join(starts)})?")
    parts.append('")"')
    return " ".join(parts)


_TERMINALS = [
    "field ::= [A-Za-z_] [A-Za-z0-9_]{0,31}",
    'string ::= "\\"" char{0,300} "\\""',
    'char ::= [^"\\\\\\n] | "\\\\" ["\\\\nt]',
]


def _references(inputs: Sequence[str]) -> list[str]:
    rules = [
        'ref ::= name ("." field | "[" [0-9]{1,3} "]"){0,6}',
        'path ::= name ("." field | "[" [0-9]{1,3} "]"){1,6}',
        'bind ::= "r" [1-9]',  # fixed result names: a small model cannot invent one to read from
        'name ::= bind | "item"',
    ]
    if inputs:
        keys = " | ".join(_literal(k) for k in sorted(inputs, key=len, reverse=True))
        rules.append(f'goalref ::= "goal." ({keys})')
    return rules


#: Field names every result can have: a list, an observed value, a computed total.
_COMMON_FIELDS = ("items", "value", "total", "rows", "text")
_MAX_FIELD_NAMES = 200


def _field_names(node: Mapping[str, Any], root: Mapping[str, Any], depth: int = 0) -> set[str] | None:
    """Every declared property name under ``node``; None when some object is open (any name may exist)."""

    node = deref(node, root)
    types = types_of(node)
    if depth > 6 or not node:
        return None
    if "array" in types or "items" in node:
        return _field_names(node.get("items") or {}, root, depth + 1)
    if "object" not in types and "properties" not in node:
        return set()
    properties = node.get("properties")
    if not properties:
        return None
    names = set(properties)
    for sub in properties.values():
        inner = _field_names(sub, root, depth + 1)
        if inner is None:
            return None
        names |= inner
    return names


def _field_rule(capabilities: Sequence[Capability]) -> str | None:
    """``field`` limited to the listed commands' output fields, when all of them declare theirs."""

    names: set[str] = set(_COMMON_FIELDS)
    for capability in capabilities:
        schema = capability.output.schema_
        found = _field_names(schema, schema) if schema else None
        if found is None:
            return None
        names |= {n for n in found if _IDENTIFIER.fullmatch(n)}
    if not capabilities or len(names) > _MAX_FIELD_NAMES:
        return None
    return "field ::= " + " | ".join(_literal(n) for n in sorted(names, key=lambda n: (-len(n), n)))


#: A goal that states a condition or "each": only then may a plan branch or loop.
_CONDITIONAL = re.compile(r"(?<![a-z])(?:if|unless|otherwise|whether|in case|only when|when it|as long as|else)"
                          r"(?![a-z])", re.I)
_REPEATED = re.compile(r"(?<![a-z])(?:each|every|all (?:of )?(?:my|the|these|those))(?![a-z])", re.I)


def control_flow(goal: str) -> tuple[bool, bool]:
    """``(may branch, may loop)``: the person's words say so; a small model otherwise invents branches."""

    return bool(_CONDITIONAL.search(goal)), bool(_REPEATED.search(goal))


def plan_grammar(capabilities: Sequence[Capability], inputs: Sequence[str] = (), *, human: bool = False,
                 branches: bool = True, loops: bool = True) -> str:
    """GBNF for the canonical spelling: one statement per line, two-space blocks.

    ``human`` offers click and type steps, for plans made with a page in view.
    """

    has_goal = bool(inputs)
    ordered = sorted(capabilities, key=lambda c: (c.name, c.id))
    # Choosing from several lists is for goals across sites; offered on one site, a small
    # model writes it for no reason and reads from the wrong list.
    more = '(", " ref){0,3} ' if len({c.site for c in ordered}) > 1 else ""
    steps = ["call", "observe", "pause"] + (["human"] if human else [])
    blocks = (["ifblock"] if branches else []) + (["forblock"] if loops else [])
    top = " | ".join([*steps, *blocks])
    lines = [
        f"root ::= top{{1,{MAX_STATEMENTS}}} | top{{0,{MAX_STATEMENTS - 1}}} done",
        f"top ::= {top}",
        f'inner ::= "  " ({" | ".join(steps)} | nested)',
        'nested ::= "if " cond ":\\n" ("  " inner2){1,3} ("  else:\\n" ("  " inner2){1,3})?',
        f'inner2 ::= "  " ({" | ".join(steps)})',
        'call ::= (bind " = ")? "call " cap "\\n"',
    ]
    if ordered:
        lines.append("cap ::= " + " | ".join(f"cap{i}" for i in range(len(ordered))))
        lines.extend(f"cap{i} ::= {_call_rule(c, has_goal)}" for i, c in enumerate(ordered))
    else:
        lines[1] = "top ::= pause" + (" | human" if human else "")
        lines.append('cap ::= "none()"')
    if human:
        source = "path | goalref" if has_goal else "path"
        lines.append(f'human ::= "human click " string "\\n" | "human type " string " " ({source}) "\\n"')
    lines += [
        f'observe ::= bind " = observe " ref {more}" : " typename "\\n"',
        f'ifblock ::= "if " cond ":\\n" inner{{1,{MAX_BLOCK}}} ("else:\\n" inner{{1,{MAX_BLOCK}}})? '
        '(("end" | "endif") "\\n")?',
        f'forblock ::= "for item in " ref " max " integer ":\\n" loopinner{{1,{MAX_BLOCK}}} '
        '(("end" | "endfor") "\\n")?',
        'loopinner ::= "  " (' + " | ".join(steps) + ")",
        'pause ::= "pause clarification " string "\\n"',
        'done ::= "done answer=" string "\\n"',
        'cond ::= path " " cmp " " value | "not_empty " ref | "empty " ref',
        'cmp ::= "==" | "!=" | "<" | "<=" | ">" | ">=" | "contains"',
        "value ::= string | number | date | \"true\" | \"false\" | " + ("path | goalref" if has_goal else "path"),
        "typename ::= [A-Za-z] [A-Za-z0-9_]{0,23}",
        'integer ::= "-"? [0-9]{1,9}',
        'number ::= "-"? [0-9]{1,9} ("." [0-9]{1,4})?',
        'date ::= "\\""? [0-9]{4} "-" [0-9]{2} "-" [0-9]{2} "\\""?',
        'time ::= "\\""? [0-9]{2} ":" [0-9]{2} "\\""?',
        *_TERMINALS,
        *_references(inputs),
    ]
    fields = _field_rule(ordered)
    if fields is not None:
        lines = [fields if line.startswith("field ::=") else line for line in lines]
    return "\n".join(lines) + "\n"


def repair_grammar(candidates: Sequence[str]) -> str:
    """At most two operations over the candidate ids, or one question (SUR-19).

    A repair request carries no goal inputs, so any ``goal.<name>`` parses; the
    executor rejects a name the goal does not give.
    """

    ops = ['("scroll" | "wait" | "back")']
    lines = ["root ::= pause | op op?", 'pause ::= "pause clarification " string "\\n"']
    if candidates:
        ops = ['("click " | "read ") id', '("type " | "choose ") id " " (path | "goal." field)', *ops]
        lines.append("id ::= " + " | ".join(_literal(c) for c in candidates))
        lines.extend(_references(()))
        lines.append(_TERMINALS[0])
    lines.append(f'op ::= ({" | ".join(ops)}) "\\n"')
    lines.extend(_TERMINALS[1:])
    return "\n".join(lines) + "\n"
