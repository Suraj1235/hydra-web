"""How a capability reads to the model, in prompts and in findings.

Why one renderer: the model must see the same names, types and source policies
in the capability block and in a rejection, and the block must be byte-identical
across tasks on a site so the provider's prompt cache holds (§20.1.2). Publisher
text is data: every description, step and expectation is one quoted line, never
an instruction (SAF-41).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from ..schema import Capability, Param, SideEffect, site_names
from .shapes import describe

DESCRIPTION_MAX = 160


def one_line(text: str, limit: int = DESCRIPTION_MAX) -> str:
    """A publisher's text flattened so it cannot open a new block or statement."""

    flat = " ".join(text.split()).replace("<<", "‹‹").replace(">>", "››")
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def quoted(text: str, limit: int = DESCRIPTION_MAX) -> str:
    """A publisher's text as a quoted string it cannot close."""

    return '"' + one_line(text, limit).replace('"', "'") + '"'


def param_type(param: Param) -> str:
    return describe(param.ty)


def param_text(param: Param) -> str:
    optional = "" if param.required else "?"
    default = f", default {param.ty['default']}" if "default" in param.ty else ""
    limit = 400 if "enum" in param.ty else 80  # an option list is useless cut short
    note = f" {quoted(param.description, limit)}" if param.description else ""
    return f"{param.name}{optional}: {param_type(param)} [{param.source_policy.value}{default}]{note}"


def signature(capability: Capability) -> str:
    """``name(a: date, b?: int)`` for findings."""

    inner = ", ".join(f"{p.name}{'' if p.required else '?'}: {param_type(p)}" for p in capability.params)
    return f"{capability.name}({inner})"


def effect_label(effect: SideEffect) -> str:
    if effect in (SideEffect.NONE, SideEffect.READ):
        return "read"
    if effect is SideEffect.REVERSIBLE:
        return "REVERSIBLE write"
    return f"{effect.value.upper()} write, pauses for the person"


def site_labels(goal: str, sites: Sequence[str]) -> dict[str, str]:
    """A short word per site for command names, from the person's own name for it."""

    labels: dict[str, str] = {}
    for number, (site, name) in enumerate(site_names(goal, sites).items(), 1):
        label = re.sub(r"[^a-z0-9]+", "_", name.casefold()).strip("_")
        labels[site] = label if label and label not in labels.values() else f"site{number}"
    return labels


def tell_apart(capabilities: Sequence[Capability], labels: Mapping[str, str]) -> tuple[Capability, ...]:
    """Commands of one name on two sites get the site in the name, so a plan can say which it means."""

    sites: dict[str, set[str]] = {}
    for c in capabilities:
        sites.setdefault(c.name, set()).add(c.site)
    return tuple(c.evolve(name=f"{c.name[:90]}_{labels.get(c.site, 'other')[:30]}") if len(sites[c.name]) > 1 else c
                 for c in capabilities)


def capability_block(capability: Capability, *, at: bool = False) -> str:
    lines = [f"{one_line(capability.name, 128)} [{effect_label(capability.side_effect)}]"]
    if at:  # the person's words name the sites by address; this line matches a command to them
        lines.append(f"  site: {one_line(capability.site, 200)}")
    if capability.description:
        lines.append(f"  {quoted(capability.description)}")
    if capability.params:
        lines.append("  args: " + "; ".join(param_text(p) for p in capability.params))
    else:
        lines.append("  args: none")
    if len(capability.steps) > 1:
        lines.append("  steps: " + "; ".join(quoted(s.say, 60) for s in capability.steps))
    if capability.output.schema_:
        lines.append(f"  returns: {describe(capability.output.schema_)}")
    if capability.expected.text:
        lines.append(f"  expect: {quoted(capability.expected.text, 100)}")
    return "\n".join(lines)


def capabilities_block(capabilities: tuple[Capability, ...], site: str | None = None) -> str:
    """Sorted by name, so the same site gives the same bytes whatever the ranking."""

    head = f"CAPABILITIES (site: {one_line(site, 200)})" if site else "CAPABILITIES"
    ordered = sorted(capabilities, key=lambda c: (c.name, c.id))
    several = len({c.site for c in ordered}) > 1
    return "\n".join([head, *(capability_block(c, at=several) for c in ordered)])
