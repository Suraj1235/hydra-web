"""Plan a task over the tools of admitted servers: one program, checked, one retry (plan/script.py).

Why here: like :mod:`.planner`, the model is asked once from the person's words and the tool
signatures, and the harness checks what it wrote before anything runs. It sees no tool output, so
nothing a tool returns can add or change a call.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from ..model.prompts import SCRIPT_REVIEW, CallKind, Prompt, script_prompt
from ..model.providers import TRUNCATED, BaseProvider, ModelError
from ..ports import CommandStore, ModelUsage, Retriever
from ..schema import Capability, DescriptorState, McpBinding, Param, constants
from .render import one_line
from .script import WRAPPERS, Tool, calls_tools, check, not_applicable, reads_free_text, source_of
from .shapes import deref, types_of

PLAN_TOKENS = 4_000
MAX_TOOLS = 96
_RETRIES = 1
_REFERENCE = re.compile(r"url|uri|link|href|path|file", re.IGNORECASE)  # an argument that names what to open


@dataclass(frozen=True)
class ToolPlan:
    source: str
    tools: Mapping[str, Capability]  # the name the program uses -> the command
    specs: Mapping[str, Tool]
    params: Mapping[str, Mapping[str, Param]]  # per tool, the program's argument name -> parameter
    model_calls: int = 1
    usage: ModelUsage = ModelUsage(requests=0)
    rejections: tuple[str, ...] = ()


def _added(total: ModelUsage, more: ModelUsage) -> ModelUsage:
    return ModelUsage(total.input_tokens + more.input_tokens, total.cached_input_tokens + more.cached_input_tokens,
                      total.output_tokens + more.output_tokens, total.requests + more.requests,
                      total.wall_ms + more.wall_ms)


def _identifier(text: str) -> str:
    name = re.sub(r"\W", "_", text)
    return name if name.isidentifier() else f"t_{name}"


def _type(node: Any, root: Mapping[str, Any], depth: int = 0) -> str:
    node = deref(node, root)
    options = node.get("anyOf") or node.get("oneOf")
    if options:
        return " | ".join(dict.fromkeys(_type(o, root, depth) for o in options))
    if "enum" in node:
        return " | ".join(repr(v) for v in list(node["enum"])[:20])
    kinds = types_of(node)
    if "array" in kinds:
        return f"list[{_type(node.get('items', {}), root, depth)}]"
    if "object" in kinds:
        properties = node.get("properties")
        if properties and depth < 3:
            return "{" + ", ".join(f'"{k}": {_type(v, root, depth + 1)}' for k, v in list(properties.items())[:32]) + "}"
        return "dict"
    names = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "null": "None"}
    text = " | ".join(names.get(k, k) for k in sorted(kinds)) or "any"
    if node.get("format") in ("date", "date-time"):
        text += f" ({node['format']})"
    return text


def _returns(capability: Capability) -> str:
    schema = capability.output.schema_
    if not schema:
        return "any"
    properties = schema.get("properties") or {}
    if len(properties) == 1 and next(iter(properties)) in WRAPPERS:
        return _type(next(iter(properties.values())), schema)
    return _type(schema, schema)


def signatures(capabilities: list[Capability]) -> tuple[str, ToolPlan]:
    """The TOOLS block of the prompt, and the names it gives."""

    tools: dict[str, Capability] = {}
    specs: dict[str, Tool] = {}
    params: dict[str, dict[str, Param]] = {}
    lines = ["TOOLS"]
    for capability in sorted(capabilities, key=lambda c: (c.name, c.id)):
        base = name = _identifier(capability.name)
        number = 2
        while name in tools:
            name, number = f"{base}_{number}", number + 1
        tools[name] = capability
        params[name] = {_identifier(p.name): p for p in capability.params}
        specs[name] = Tool(name, tuple(params[name]), frozenset(n for n, p in params[name].items() if p.required),
                           capability.side_effect.is_write)
        shown = []
        for alias, p in params[name].items():
            default = f" = {p.ty['default']!r}" if "default" in p.ty else "" if p.required else " = None"
            shown.append(f"{alias}: {_type(p.ty, p.ty)}{default}")
        returns = '{"status": ...}' if capability.side_effect.is_write else _returns(capability)
        kind = "  [changes something]" if capability.side_effect.is_write else ""
        lines.append(f"{name}({', '.join(shown)}) -> {returns}{kind}")
        if capability.description:
            lines.append(f"  {one_line(capability.description, 500)}")
        lines += [f"    {alias}: {one_line(p.description, 200)}" for alias, p in params[name].items() if p.description]
    return "\n".join(lines), ToolPlan("", tools, specs, params)


class ToolPlanner:
    def __init__(self, model: BaseProvider, store: CommandStore, retriever: Retriever) -> None:
        self.model = model
        self.store = store
        self.retriever = retriever

    async def capabilities(self, goal: str) -> list[Capability]:
        """The admitted tools this goal may use; empty when something else is a candidate too."""

        found: list[Capability] = []
        for site in await self.store.sites():
            found += [c for c in await self.store.capabilities_for_site(site) if isinstance(c.binding, McpBinding)
                      and c.validation.state in (DescriptorState.ADMITTED, DescriptorState.VALIDATED)]
        if not found or len(found) > MAX_TOOLS:
            return []
        ranked = await self.retriever.shortlist(goal, limit=constants.SHORTLIST_SIZE)
        return found if all(isinstance(s.capability.binding, McpBinding) for s in ranked) else []

    def rebuild(self, capabilities: list[Capability], source: str) -> ToolPlan:
        """The plan of a run that stopped: the same program over the same names."""

        _, names = signatures(capabilities)
        return ToolPlan(source, names.tools, names.specs, names.params)

    async def plan(self, goal: str, capabilities: list[Capability], today: date) -> tuple[ToolPlan | None,
                                                                                          int, ModelUsage,
                                                                                          tuple[str, ...]]:
        """``(plan or None, model calls, usage, why each rejected program was)``."""

        block, names = signatures(capabilities)
        usage = ModelUsage(requests=0)
        rejections: list[str] = []
        rejection = ""
        for attempt in range(1 + _RETRIES):
            prompt: Prompt = script_prompt(goal, block, today=today, rejection=rejection)
            assert prompt.kind is CallKind.PLAN
            reply = await self.model.complete(prompt, max_tokens=PLAN_TOKENS)
            usage = _added(usage, reply.usage)
            source = source_of(reply.text)
            if not_applicable(source):
                return None, attempt + 1, usage, tuple(rejections)
            problems = (["the program was cut off; write a shorter one"] if reply.finish in TRUNCATED
                        else check(source, names.specs, goal))
            if not problems and not calls_tools(source, names.specs):
                problems = ["the program calls no tool"]
            if not problems:
                calls = attempt + 1
                if reads_free_text(source):
                    opened = [f"{t.name}({p})" for t in names.specs.values() if not t.write
                              for p in t.params if _REFERENCE.search(p)]
                    openers = f"Tools here that open one: {', '.join(opened[:8])}. " if opened else ""
                    again = script_prompt(goal, block, today=today, rejection=(
                        f"Your program:\n{source}\n\n{SCRIPT_REVIEW.format(openers=openers)}"))
                    try:
                        reply = await self.model.complete(again, max_tokens=PLAN_TOKENS)
                    except ModelError as error:  # the checked program stands
                        usage = _added(usage, error.usage)
                    else:
                        usage, calls = _added(usage, reply.usage), calls + 1
                        reviewed = source_of(reply.text)
                        if (reply.finish not in TRUNCATED and not check(reviewed, names.specs, goal)
                                and calls_tools(reviewed, names.specs)):
                            source = reviewed
                return (ToolPlan(source, names.tools, names.specs, names.params, calls, usage,
                                 tuple(rejections)), calls, usage, tuple(rejections))
            rejection = ("Your previous program was rejected.\nPrevious program:\n" + source[:6000] + "\nProblems:\n"
                         + "\n".join(f"- {p}" for p in problems[:8]) + "\nWrite the whole corrected program.")
            rejections.append("; ".join(problems[:8])[:800])
        return None, 1 + _RETRIES, usage, tuple(rejections)
