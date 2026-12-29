"""Run a workflow binding: its calls in dependency order, fed by typed values (§11.3).

Why: values pass between calls as data with their evidence, never as text for a
model to copy. Independent calls run together within the per-site limit; a
failed call skips only what depends on it, and the result says which calls were
not reached (partial completion, §14.10.1). Writes inside a workflow meet the
same pause rules as anywhere else.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from ..ports import BoundArg, StepResult
from ..schema import (ArgValue, Capability, FailureClass, SourcePolicy, Verdict, WorkflowBinding, constants,
                      json_path_values, jsonable)
from .base import Call, Services
from .remote import Infeasible
from .types import RungResult

__all__ = ["node_data", "run_workflow"]

RunNode = Callable[[Capability, Mapping[str, BoundArg], Call], Awaitable[StepResult]]


def node_data(capability: Capability, result: StepResult) -> Any:
    """A call's output as JSON again, so an edge path reads it: scalars, the list, and ``rows``."""

    scalars: dict[str, Any] = {}
    for name, value in result.values.items():
        node = scalars
        *parents, leaf = name.split(".")
        for part in parents:
            node = node.setdefault(part, {}) if isinstance(node.get(part, {}), dict) else node
        node[leaf] = value.value
    rows = []
    key = "rows"
    for row in result.rows:
        plain: dict[str, Any] = {}
        for name, value in row.items():
            node = plain
            *parents, leaf = name.split(".")
            for part in parents:
                node = node.setdefault(part, {})
            node[leaf] = value.value
            if value.name and "[" in value.name:
                key = value.name.split("[", 1)[0]
        rows.append(plain)
    if capability.output.schema_.get("type") == "array":
        return rows
    data = dict(scalars)
    if rows:
        data[key] = rows
        data["rows"] = rows
    return data


def _evidence_of(result: StepResult) -> str | None:
    for value in result.values.values():
        return value.evidence
    for row in result.rows:
        for value in row.values():
            return value.evidence
    return result.evidence[0].id if result.evidence else None


def _bound(arg: ArgValue, call: Call, outputs: Mapping[str, tuple[Any, str | None]]) -> BoundArg | None:
    if arg.type == "param" or arg.type == "goal":
        return call.args.get(arg.name if arg.type == "param" else arg.key)
    if arg.type == "secret":
        return BoundArg(None, SourcePolicy.PERSON_SAVED, handle=arg.handle)
    if arg.type == "literal":
        return BoundArg(jsonable(arg.value), arg.policy or SourcePolicy.MODEL_CHOICE)
    data, evidence = outputs.get(arg.name, (None, None))
    value: Any = data
    for key in arg.path:
        try:
            value = value[key]
        except (KeyError, IndexError, TypeError):
            return None
    return None if value is None else BoundArg(value, SourcePolicy.PAGE_OPTION, evidence=evidence)


def _node_args(binding: WorkflowBinding, name: str, call: Call,
               outputs: Mapping[str, tuple[Any, str | None]]) -> dict[str, BoundArg] | str:
    node = next(n for n in binding.nodes if n.name == name)
    args: dict[str, BoundArg] = {}
    for key, value in node.args.items():
        bound = _bound(value, call, outputs)
        if bound is not None:
            args[key] = bound
    for edge in binding.edges:
        if edge.target != name:
            continue
        data, evidence = outputs[edge.source]
        for param, path in edge.inputs.items():
            found = json_path_values(data, path)
            if not found:
                return f"{edge.source} returned nothing at {path}"
            args[param] = BoundArg(found[0] if len(found) == 1 else found, SourcePolicy.PAGE_OPTION,
                                   evidence=evidence)
    return args


def _parents(binding: WorkflowBinding) -> dict[str, set[str]]:
    parents: dict[str, set[str]] = {node.name: set() for node in binding.nodes}
    for edge in binding.edges:
        parents[edge.target].add(edge.source)
    for node in binding.nodes:  # a $var argument is a dependency too
        for value in node.args.values():
            if value.type == "var" and value.name in parents and value.name != node.name:
                parents[node.name].add(value.name)
    return parents


async def run_workflow(services: Services, call: Call, binding: WorkflowBinding, result: RungResult,
                       run_node: RunNode) -> RungResult:
    if call.depth >= services.options.workflow_depth:
        raise Infeasible("workflows nest too deeply")
    if services.store is None:
        raise Infeasible("a workflow needs the command store")
    capabilities: dict[str, Capability] = {}
    for node in binding.nodes:
        found = await services.store.get_capability(node.capability)
        if found is None:
            raise Infeasible(f"the call {node.name} names a command that is gone", drift=True)
        capabilities[node.name] = found
    parents = _parents(binding)
    limits: dict[str, asyncio.Semaphore] = {}
    page_lock = asyncio.Lock()
    outputs: dict[str, tuple[Any, str | None]] = {}
    results: dict[str, StepResult] = {}
    problems: dict[str, str] = {}
    pending = [node.name for node in binding.nodes]

    async def run_one(name: str) -> None:
        args = _node_args(binding, name, call, outputs)
        if isinstance(args, str):
            problems[name] = args
            return
        capability = capabilities[name]
        limit = limits.setdefault(capability.site, asyncio.Semaphore(constants.PARALLEL_READS_PER_SITE))
        async with limit:
            if capability.request_bindings():
                step = await run_node(capability, args, call)
            else:
                async with page_lock:  # one tab: page commands take turns
                    step = await run_node(capability, args, call)
        results[name] = step
        if step.verdict is Verdict.PASSED:
            outputs[name] = (node_data(capability, step), _evidence_of(step))
        else:
            problems[name] = step.detail or step.verdict.value

    while pending:
        ready = [name for name in pending if parents[name] <= set(outputs)]
        blocked = [name for name in pending if parents[name] & set(problems)]
        for name in blocked:
            pending.remove(name)
            problems[name] = f"not reached: {', '.join(sorted(parents[name] & set(problems)))} did not finish"
        ready = [name for name in ready if name in pending]
        if not ready:
            if not blocked:
                break
            continue
        for name in ready:
            pending.remove(name)
        await asyncio.gather(*(run_one(name) for name in ready))

    sinks = {node.name for node in binding.nodes} - {edge.source for edge in binding.edges}
    for node in binding.nodes:
        step = results.get(node.name)
        if step is None:
            continue
        result.evidence.extend(step.evidence)
        result.requests.extend(step.requests)
        result.wall = result.wall or step.wall
        result.values.update({f"{node.name}.{k}": v for k, v in step.values.items()})
        if node.name in sinks:
            result.rows.extend(dict(row) for row in step.rows)
    result.acted = bool(results)
    failed = [r for r in results.values() if r.verdict is Verdict.FAILED]
    unsure = [r for r in results.values() if r.verdict is Verdict.UNSURE]
    if not problems and not pending and len(results) == len(binding.nodes):
        result.verdict = Verdict.PASSED
        return result
    result.descend = False  # a partly run workflow is not run again another way
    listed = "; ".join(f"{name}: {why}" for name, why in problems.items())
    result.verdict = Verdict.UNSURE if unsure and not failed else Verdict.FAILED
    result.failure = next((r.failure for r in failed + unsure if r.failure), None)
    if any(r.verdict is Verdict.PASSED for r in results.values()):
        result.failure = result.failure or FailureClass.PARTIAL_COMPLETION
    result.detail = f"not every call of the workflow finished: {listed}"
    return result
