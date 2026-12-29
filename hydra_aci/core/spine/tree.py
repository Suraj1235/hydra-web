"""The task tree (§11.6, §13.1): the run's state, not a browser session or a chat.

Why: the root is the person's goal, children are sites, list items or nested
loops, and values pass between nodes as typed values with their evidence ids.
Every status move goes through the kernel's table, so a node cannot be run
after its task was cancelled.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..ports import IdSource, Kernel, Store
from ..schema import (Budget, FailureClass, FrozenDict, GoalValue, IllegalTransition, KernelUnit, Loop, NodeOutcome,
                      NodeStatus, NodeSummary, TaskNode, TaskTreeSummary, TimedValue)


class TaskTree:
    def __init__(self, task_id: str, store: Store, kernel: Kernel, ids: IdSource) -> None:
        self.task_id = task_id
        self.store = store
        self.kernel = kernel
        self.ids = ids
        self.root: str | None = None
        self.nodes: dict[str, TaskNode] = {}
        self.failures: dict[str, tuple[FailureClass | None, str]] = {}

    async def add(self, goal: str, *, parent: str | None = None, loop: Loop = Loop.PROCEDURE,
                  budget: Budget | None = None, inputs: Mapping[str, Any] | None = None) -> str:
        node = TaskNode(id=self.ids.new_id("node"), goal=goal[:2000], loop=loop, budget=budget or Budget(),
                        inputs=FrozenDict(inputs or {}))
        self.nodes[node.id] = node
        await self.store.put_node(self.task_id, node)
        if parent is None:
            self.root = self.root or node.id
        else:
            await self.set(parent, children=(*self.nodes[parent].children, node.id))
        return node.id

    async def set(self, node_id: str, **changes: Any) -> None:
        self.nodes[node_id] = self.nodes[node_id].evolve(**changes)
        await self.store.put_node(self.task_id, self.nodes[node_id])

    async def move(self, node_id: str, event: str, to: NodeStatus | None = None) -> None:
        status = await self.kernel.apply_node(self.task_id, node_id, event, to=to)
        await self.set(node_id, status=status)

    async def start(self, node_id: str) -> None:
        status = self.nodes[node_id].status
        if status is NodeStatus.PENDING:
            await self.move(node_id, "ready")
            status = NodeStatus.READY
        if status is NodeStatus.READY:
            await self.move(node_id, "run")
        elif status in (NodeStatus.PAUSED, NodeStatus.WAITING):
            await self.move(node_id, "resume")

    async def finish(self, node_id: str, status: NodeStatus, *, failure: FailureClass | None = None,
                     detail: str = "") -> None:
        if failure is not None or detail:
            self.failures[node_id] = (failure, detail[:2000])
        if self.nodes[node_id].status.terminal:
            return
        try:
            await self.start(node_id)
            await self.move(node_id, "finish", to=status)
        except IllegalTransition:
            state = await self.kernel.state_of(KernelUnit.NODE, node_id)
            if state is None or not NodeStatus(state).terminal:
                raise
            await self.set(node_id, status=NodeStatus(state))

    async def output(self, node_id: str, values: Mapping[str, TimedValue | GoalValue]) -> list[str]:
        """Record typed outputs; a site value whose evidence is not stored is refused (SPN-03)."""

        outputs: dict[str, Any] = dict(self.nodes[node_id].outputs)
        evidence = list(self.nodes[node_id].evidence)
        refused = []
        for name, value in values.items():
            if isinstance(value, TimedValue):
                if await self.store.get_evidence(value.evidence) is None:
                    refused.append(name)
                    continue
                if value.evidence not in evidence:
                    evidence.append(value.evidence)
            outputs[name] = value
        await self.set(node_id, outputs=FrozenDict(outputs), evidence=tuple(evidence))
        return refused

    def outcomes(self) -> list[NodeOutcome]:
        out = []
        for node in self.nodes.values():
            failure, detail = self.failures.get(node.id, (None, ""))
            out.append(NodeOutcome(id=node.id, status=node.status, failure=failure, detail=detail))
        return out

    def summary(self) -> TaskTreeSummary:
        return TaskTreeSummary(root=self.root, nodes=tuple(
            NodeSummary(id=n.id, goal=n.goal, status=n.status, failure=self.failures.get(n.id, (None, ""))[0],
                        children=n.children)
            for n in self.nodes.values()))

    async def load(self) -> None:
        """Rebuild from the store after a restart; the first node without a parent is the root."""

        nodes = await self.store.task_nodes(self.task_id)
        self.nodes = {n.id: n for n in nodes}
        children = {c for n in nodes for c in n.children}
        self.root = next((n.id for n in nodes if n.id not in children), None)
