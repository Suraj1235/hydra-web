"""Order independent reads so the shortest-lived values are read last (§13.2, SPN-12).

Why: a value's age is measured from its read, so fares read just before the
answer need fewer re-reads at return. Only adjacent stateless request reads are
reordered: a page or component read may depend on the page state an earlier step
left, which the plan text does not say. The order costs no model call.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ..schema import (FRESHNESS_WINDOWS_S, CallOp, Capability, ComponentBinding, ForEachOp, FreshnessClass,
                      IfOp, PageBinding, PlanOp, PlanProgram, VarRef)

_UNKNOWN_WINDOW = FRESHNESS_WINDOWS_S[FreshnessClass.SCHEDULE]
_SHORT_WINDOW = FRESHNESS_WINDOWS_S[FreshnessClass.PRICE]


def window(capability: Capability) -> float:
    """The shortest freshness window among the values a command returns."""

    windows = [FRESHNESS_WINDOWS_S[c.freshness] for c in capability.output.classes]
    return min(windows) if windows else _UNKNOWN_WINDOW


def stateless_read(capability: Capability) -> bool:
    return (not capability.side_effect.is_write and capability.binding is not None and not capability.layouts
            and not isinstance(capability.binding, (ComponentBinding, PageBinding)))


def _needs(op: CallOp, after: tuple[str, ...]) -> set[str]:
    return {value.name for value in op.args.values() if isinstance(value, VarRef)} | set(after)


def order_reads(program: PlanProgram, capabilities: Sequence[Capability],
                after: Mapping[str, tuple[str, ...]] | None = None) -> tuple[PlanProgram, tuple[str, ...]]:
    """The reordered program and the paths of short-window reads that must stay early."""

    by_id = {c.id: c for c in capabilities}
    after = after or {}
    early: list[str] = []

    def arrange(run: list[tuple[CallOp, str]], prefix: str, start: int) -> list[PlanOp]:
        pending = list(run)
        placed: list[tuple[CallOp, str]] = []
        while pending:
            waiting_on = {op.bind for op, _ in pending if op.bind}
            ready = [(op, path) for op, path in pending
                     if not (_needs(op, after.get(path, ())) & (waiting_on - {op.bind}))]
            ready = ready or pending[:1]
            # A dependent read that needs a short-lived one still waits; longest window first.
            chosen = max(ready, key=lambda item: window(by_id[item[0].cap]))
            pending.remove(chosen)
            placed.append(chosen)
        for index, (op, path) in enumerate(placed):
            if window(by_id[op.cap]) <= _SHORT_WINDOW and op.bind and any(
                    op.bind in _needs(later, after.get(later_path, ())) for later, later_path in placed[index + 1:]):
                early.append(f"{prefix}[{start + index}]")
        return [op for op, _ in placed]

    def visit(ops: tuple[PlanOp, ...], prefix: str) -> tuple[PlanOp, ...]:
        out: list[PlanOp] = []
        run: list[tuple[CallOp, str]] = []

        def flush() -> None:
            if run:
                out.extend(arrange(run, prefix, len(out)))
                run.clear()

        for index, op in enumerate(ops):
            path = f"{prefix}[{index}]"
            capability = by_id.get(op.cap) if isinstance(op, CallOp) else None
            if isinstance(op, CallOp) and capability is not None and stateless_read(capability):
                if op.bind and any(other.bind == op.bind for other, _ in run):
                    flush()  # a rebinding keeps its place
                run.append((op, path))
                continue
            flush()
            if isinstance(op, IfOp):
                op = op.evolve(then=visit(op.then, f"{path}.then"),
                               otherwise=visit(op.otherwise, f"{path}.otherwise"))
            elif isinstance(op, ForEachOp):
                op = op.evolve(body=visit(op.body, f"{path}.body"))
            out.append(op)
        flush()
        return tuple(out)

    return program.evolve(ops=visit(program.ops, "ops")), tuple(early)
