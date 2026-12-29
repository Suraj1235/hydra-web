"""Task, node, context and lease states change only as §13.8's tables say."""

from __future__ import annotations

import itertools

import pytest

from core_kernel_support import account, effect
from hydra_aci.core import schema as s
from hydra_aci.core.kernel import KernelRefused, SqliteKernel
from hydra_aci.core.store import SqliteStore
from hydra_aci.core.testing import START, FakeClock, RecordingSink

# The shortest legal way into each state, by event.
_TASK_PATHS: dict[str, list[tuple[str, str | None]]] = {
    "created": [], "planned": [("plan", None)], "running": [("plan", None), ("start", None)],
    "waiting": [("plan", None), ("start", None), ("wait", None)],
    "suspended": [("plan", None), ("start", None), ("suspend", None)],
    "done": [("plan", None), ("start", None), ("finish", "done")],
    "partial": [("plan", None), ("start", None), ("finish", "partial")],
    "failed": [("plan", None), ("start", None), ("finish", "failed")], "cancelled": [("cancel", None)],
}
_NODE_PATHS: dict[str, list[tuple[str, str | None]]] = {
    "pending": [], "ready": [("ready", None)], "running": [("ready", None), ("run", None)],
    "waiting": [("ready", None), ("run", None), ("wait", None)],
    "paused": [("ready", None), ("run", None), ("pause", None)],
    **{end: [("ready", None), ("run", None), ("finish", end)] for end in
       ("done", "partial", "unsure", "blocked", "failed")},
}


def _cases(unit: s.KernelUnit) -> list[tuple[str, str]]:
    states = {s.KernelUnit.TASK: s.TaskState, s.KernelUnit.NODE: s.NodeStatus}[unit]
    events = sorted({event for _, event in s.TRANSITIONS[unit]})
    return [(state.value, event) for state, event in itertools.product(states, events)]


@pytest.mark.asyncio
async def test_every_task_state_and_event_pair_follows_table_35(kernel: SqliteKernel) -> None:
    """SPN-88, SPN-89: legal ones move; every other is refused, unchanged and logged."""

    async def arrive(task: str, state: str) -> None:
        for step, to in _TASK_PATHS[state]:
            await kernel.apply_task(task, step, to=None if to is None else s.TaskState(to))

    rejected = legal = 0
    for state, event in _cases(s.KernelUnit.TASK):
        targets = s.TRANSITIONS[s.KernelUnit.TASK].get((state, event), frozenset())
        for target in sorted(targets):
            task = f"legal{legal}"
            await arrive(task, state)
            assert await kernel.apply_task(task, event, to=s.TaskState(target)) == target
            legal += 1
        if not targets:
            task = f"illegal{rejected}"
            await arrive(task, state)
            before = await kernel.state_of(s.KernelUnit.TASK, task)
            with pytest.raises(s.IllegalTransition):
                await kernel.apply_task(task, event)
            assert await kernel.state_of(s.KernelUnit.TASK, task) == before
            rejected += 1
    assert legal == sum(len(t) for t in s.TRANSITIONS[s.KernelUnit.TASK].values())
    assert rejected and len(await kernel.rejections(1000)) == rejected


@pytest.mark.asyncio
async def test_every_node_state_and_event_pair_follows_table_35(kernel: SqliteKernel) -> None:
    """SPN-88, SPN-89 for nodes."""

    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    async def arrive(node: str, state: str) -> None:
        for step, to in _NODE_PATHS[state]:
            await kernel.apply_node("t", node, step, to=None if to is None else s.NodeStatus(to))

    rejected = legal = 0
    for state, event in _cases(s.KernelUnit.NODE):
        targets = s.TRANSITIONS[s.KernelUnit.NODE].get((state, event), frozenset())
        for target in sorted(targets):
            node = f"legal{legal}"
            await arrive(node, state)
            assert await kernel.apply_node("t", node, event, to=s.NodeStatus(target)) == target
            legal += 1
        if not targets:
            node = f"illegal{rejected}"
            await arrive(node, state)
            before = await kernel.state_of(s.KernelUnit.NODE, node)
            with pytest.raises(s.IllegalTransition):
                await kernel.apply_node("t", node, event)
            assert await kernel.state_of(s.KernelUnit.NODE, node) == before
            rejected += 1
    assert legal == sum(len(t) for t in s.TRANSITIONS[s.KernelUnit.NODE].values())
    assert rejected and len(await kernel.rejections(1000)) == rejected


@pytest.mark.asyncio
async def test_a_rejection_names_the_unit_state_event_and_caller(kernel: SqliteKernel,
                                                                 sink: RecordingSink) -> None:
    """SPN-89: logged as a defect, and reported as an event."""

    with pytest.raises(s.IllegalTransition):
        await kernel.apply_task("t", "start")
    [defect] = await kernel.rejections()
    assert (defect.unit, defect.unit_id, defect.state, defect.event) == ("task", "t", "created", "start")
    assert defect.caller == "test_a_rejection_names_the_unit_state_event_and_caller"
    assert [e.type.value for e in sink.events] == ["rejected"]


@pytest.mark.asyncio
async def test_the_stored_task_and_node_follow_the_kernel(store: SqliteStore, kernel: SqliteKernel) -> None:
    """A stale record written back by a caller cannot move a unit."""

    task = s.TaskRecord(id="t", goal="g", created_at=START, updated_at=START)
    node = s.TaskNode(id="n", goal="x")
    await store.put_task(task)
    await store.put_node("t", node)
    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    await kernel.apply_node("t", "n", "ready")
    assert (await store.get_task("t")).state is s.TaskState.RUNNING
    await store.put_task(task.evolve(root="n"))  # the caller's copy still says created
    await store.put_node("t", node.evolve(goal="y"))
    assert (await store.get_task("t")).state is s.TaskState.RUNNING
    assert (await store.get_node("n")).status is s.NodeStatus.READY


@pytest.mark.asyncio
async def test_cancelling_a_task_ends_its_nodes_and_gives_back_its_resources(
        store: SqliteStore, kernel: SqliteKernel) -> None:
    """A cancelled node ends partial; leases and browser contexts go with the task."""

    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    await kernel.apply_node("t", "n", "ready")
    await kernel.apply_node("t", "n", "run")
    await store.put_node("t", s.TaskNode(id="m", goal="stored only"))
    await kernel.leases.try_acquire(account(), "t", attended=True)
    lease = await kernel.contexts.lease("t", "n", identity=s.IdentityMode.PERSON_SESSION, site="shop.example",
                                        account_id="me")
    await kernel.contexts.opened(lease.id)

    await kernel.apply_task("t", "cancel")

    assert await kernel.state_of(s.KernelUnit.NODE, "n") == "partial"
    assert await kernel.state_of(s.KernelUnit.NODE, "m") == "partial"
    assert await kernel.leases.holder(account()) is None
    with pytest.raises(KernelRefused, match="task is cancelled"):
        await kernel.assert_may_act("t", "n", context_id=lease.id)
    with pytest.raises(s.IllegalTransition):
        await kernel.apply_node("t", "o", "ready")
    with pytest.raises(KernelRefused):
        await kernel.contexts.lease("t", "n", identity=s.IdentityMode.PERSON_SESSION, site="shop.example")
    with pytest.raises(KernelRefused, match="writes nothing more"):
        await kernel.leases.try_acquire(account(), "t", attended=True)
    assert (await kernel.reap()).contexts_closed == (lease.id,)


@pytest.mark.asyncio
async def test_a_finished_task_keeps_the_lease_covering_a_commit_in_flight(
        store: SqliteStore, kernel: SqliteKernel, clock: FakeClock) -> None:
    """SPN-96: nobody else writes until the commit is read back."""

    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    await kernel.leases.try_acquire(account(), "t", attended=True)
    await store.put_effect("t", effect("i1"))
    await kernel.apply_task("t", "finish", to=s.TaskState.FAILED)
    assert (await kernel.leases.holder(account())).task == "t"
    clock.advance(s.constants.LEASE_TTL_S + 1)
    assert (await kernel.leases.holder(account())).state is s.LeaseState.EXPIRING
    assert await kernel.leases.try_acquire(account(), "u", attended=True) is None
    await store.put_effect("t", effect("i1", state=s.EffectState.CONFIRMED))
    assert (await kernel.leases.try_acquire(account(), "u", attended=True)).task == "u"


@pytest.mark.asyncio
async def test_no_step_runs_on_a_closed_or_foreign_browser(kernel: SqliteKernel) -> None:
    """SPN-89: a step against a closed browser does not run and is not silently ignored."""

    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    for node in ("n", "other"):
        await kernel.apply_node("t", node, "ready")
        await kernel.apply_node("t", node, "run")
    lease = await kernel.contexts.lease("t", "n", identity=s.IdentityMode.AGENT, site="x.example")
    with pytest.raises(KernelRefused, match="requested"):
        await kernel.assert_may_act("t", "n", context_id=lease.id)
    await kernel.contexts.opened(lease.id)
    await kernel.assert_may_act("t", "n", context_id=lease.id)
    with pytest.raises(KernelRefused, match="another node"):
        await kernel.assert_may_act("t", "other", context_id=lease.id)
    await kernel.contexts.crashed(lease.id)
    with pytest.raises(KernelRefused, match="lost"):
        await kernel.assert_may_act("t", "n", context_id=lease.id)
    with pytest.raises(KernelRefused, match="closed"):
        await kernel.assert_may_act("t", "n", context_id="ctx_gone")
    await kernel.apply_node("t", "n", "wait")
    with pytest.raises(KernelRefused, match="node is waiting"):
        await kernel.assert_may_act("t", "n")
    with pytest.raises(KernelRefused, match="belongs"):
        await kernel.apply_node("u", "n", "resume")
    assert len(await kernel.rejections()) == 6
