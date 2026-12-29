"""Workflows: one command over a graph of commands (§15.5, LRN-63).

Why only straight-line data flow is compiled: a verified plan whose calls feed
each other becomes a graph; a plan with branches or loops depends on what the
run happened to see, so it stays a plan. Goal literals become parameters, the
class is the strictest of the parts, health is the weakest part's, and a
workflow is validated only by two runs (Table 40).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ..ports import CommandStore
from ..schema import (CallOp, Capability, CapabilityCall, Condition, ConditionKind, DescriptorState, Edge, ForEachOp,
                      GoalRef, GuidedStep, HumanOp, IfOp, Kind, LiteralValue, OperationKey, Param, ParamRef,
                      PauseKind, PausePoint, Provenance, SideEffect, Source, SubOp, Trust, ValidationKind,
                      ValidationRecord, VarRef, WorkflowBinding, constants, normalize_label, stricter, thaw_json)
from .acts import VerifiedPath
from .lifecycle import parts_of, workflow_health


def _json_path(source: Capability, path: tuple[int | str, ...]) -> str:
    """The plan's ``r1[0].id`` as a path into the call's output as the executor shapes it."""

    steps = list(path)
    if steps and isinstance(steps[0], int) and thaw_json(source.output.schema_).get("type") != "array":
        steps.insert(0, "rows")
    out = "$"
    for step in steps:
        out += f"[{step}]" if isinstance(step, int) else f".{step}" if step.isidentifier() else f"['{step}']"
    return out


def compile_workflow(path: VerifiedPath, parts: Mapping[str, Capability], *, at: datetime) -> Capability | None:
    """A workflow from one verified plan, or None when it is not a straight data flow."""

    if path.plan is None:
        return None
    ops = [op for _, op in path.plan.walk()]
    if any(isinstance(op, (IfOp, ForEachOp, SubOp, HumanOp)) for op in ops):
        return None
    calls = [op for op in ops if isinstance(op, CallOp)]
    passed = {e.capability for e in path.calls}
    if len(calls) < 2 or any(c.cap not in passed or parts.get(c.cap) is None for c in calls):
        return None
    used = [parts[c.cap] for c in calls]
    if len({c.site for c in used}) != 1:
        return None

    params: dict[str, Param] = {}
    nodes: list[CapabilityCall] = []
    edges: list[Edge] = []
    bound: dict[str, tuple[str, Capability]] = {}  # plan variable -> node name and its command

    def parameter(name: str, spec: Param) -> ParamRef:
        params.setdefault(name, spec.evolve(name=name, maps_to=()))
        return ParamRef(name=name)

    for index, (op, part) in enumerate(zip(calls, used, strict=True)):
        name = f"step{index + 1}"
        declared = {p.name: p for p in part.params}
        args: dict[str, Any] = {}
        inputs: dict[str, dict[str, str]] = {}
        for arg_name, value in op.args.items():
            spec = declared.get(arg_name)
            if spec is None:
                return None
            if isinstance(value, VarRef):
                if value.name not in bound:
                    return None
                source_name, source = bound[value.name]
                inputs.setdefault(source_name, {})[arg_name] = _json_path(source, value.path)
            elif isinstance(value, (ParamRef, GoalRef)):
                args[arg_name] = parameter(value.name if isinstance(value, ParamRef) else
                                           normalize_label(value.key) or arg_name, spec)
            elif isinstance(value, LiteralValue):
                matched = next((k for k, v in path.inputs.items() if v == value.value), None)
                args[arg_name] = parameter(matched, spec) if matched else value  # a plain constant stays
            else:
                args[arg_name] = value
        nodes.append(CapabilityCall(name=name, capability=part.id, args=args))
        edges += [Edge(source=source, target=name, inputs=mapping) for source, mapping in inputs.items()]
        if op.bind:
            bound[op.bind] = (name, part)
    if not edges:
        return None  # independent calls are a plan, not one operation

    effect = stricter(SideEffect.READ, *(c.side_effect for c in used))
    last, first = used[-1], used[0]
    telling = first.op_key.entity.lower() if first.op_key.entity != last.op_key.entity else "flow"
    key = OperationKey(site=last.site, side_effect=effect, verb=last.op_key.verb, entity=last.op_key.entity,
                       distinguishing_input=telling[:64])
    kind = ValidationKind.WORKFLOW_ACTS if effect.is_write else ValidationKind.WORKFLOW_READS
    record = ValidationRecord(state=DescriptorState.CANDIDATE, kind=kind, unvalidated_since=at,
                              health=min(c.validation.health for c in used))
    pause = PauseKind.for_side_effect(effect)
    steps = tuple(GuidedStep(say=f"call {c.name}", capability=c.id, expect=c.expected) for c in used)
    return Capability.build(
        op_key=key, description=f"{last.op_key.verb.value} {last.op_key.entity} on {last.site} in {len(used)} calls",
        kind=Kind.WORKFLOW, rung=min((c.rung for c in used), key=lambda r: r.level), source=Source.WORKFLOW,
        params=tuple(params.values()), output=last.output, binding=WorkflowBinding(nodes=tuple(nodes),
                                                                                    edges=tuple(edges)),
        steps=steps, expected=last.expected, post=(Condition(kind=ConditionKind.EXPECT, expect=last.expected),)
        if last.expected.is_exact else (), pause=PausePoint(kind=pause) if pause else None,
        identity=next((c.identity for c in used if c.side_effect.is_write), last.identity), trust=Trust.LEARNED,
        validation=record, provenance=Provenance(discovered_by=Source.WORKFLOW, discovered_at=at,
                                                 origins=tuple(dict.fromkeys(o for c in used
                                                                             for o in c.provenance.origins))))


async def cascade(store: CommandStore, part: Capability, *, at: datetime, depth: int = 0) -> list[Capability]:
    """Workflows that use ``part`` take on its health, and theirs in turn."""

    if depth >= constants.PLAN_MAX_NESTING:
        return []
    changed = []
    for capability in await store.capabilities_for_site(part.site, include_retired=True):
        if part.id not in parts_of(capability):
            continue
        found = {pid: await store.get_capability(pid) for pid in parts_of(capability)}
        found[part.id] = part
        updated = workflow_health(capability, found, at)
        if updated != capability:
            await store.put_capability(updated)
            changed.append(updated)
            changed += await cascade(store, updated, at=at, depth=depth + 1)
    return changed
