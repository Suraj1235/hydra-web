"""The browser-context pool (§13.8.5, §13.8.6): capacity, isolation, reaping and orphans."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from hydra_aci.core import schema as s
from hydra_aci.core.kernel import (ContextLease, ContextRecord, KernelRefused, Priority, SlotWaitTimeout,
                                   SqliteKernel, context_capacity)
from hydra_aci.core.kernel.process import process_token
from hydra_aci.core.store import SqliteStore
from hydra_aci.core.store.filelock import FileLock
from hydra_aci.core.testing import FakeClock

PERSON, AGENT = s.IdentityMode.PERSON_SESSION, s.IdentityMode.AGENT
GIB = 1024**3


async def _open(kernel: SqliteKernel, task: str, node: str, **kwargs: object) -> ContextLease:
    lease = await kernel.contexts.lease(task, node, **kwargs)  # type: ignore[arg-type]
    if not lease.reused:
        await kernel.contexts.opened(lease.id)
    return lease


@pytest.mark.parametrize("args,slots", [
    ({"free_bytes": 32 * GIB}, 4), ({"free_bytes": 8 * GIB}, 4), ({"free_bytes": 3 * GIB}, 4),
    ({"free_bytes": 1300 * 1024**2}, 2), ({"free_bytes": 10 * 1024**2}, 1),
    ({"device": "home_node"}, 6), ({"device": "phone"}, 1),
    ({"device": "phone", "wifi": True, "battery": 0.5}, 2), ({"device": "phone", "charging": True, "battery": 0.2}, 1),
    ({"device": "phone", "battery": 0.9}, 1),
])
def test_context_slots_follow_table_78(args: dict[str, object], slots: int) -> None:
    """SPN-113, SPN-114."""

    assert context_capacity(**args) == slots  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_persons_account_shares_one_context_and_agent_tasks_share_none(kernel: SqliteKernel) -> None:
    """SPN-120, SPN-126."""

    mine = await _open(kernel, "t1", "n1", identity=PERSON, site="shop.example", account_id="me")
    with pytest.raises(SlotWaitTimeout):
        await kernel.contexts.lease("t2", "n2", identity=PERSON, site="shop.example", account_id="me", wait_s=1)
    await kernel.contexts.release(mine)
    reused = await kernel.contexts.lease("t2", "n2", identity=PERSON, site="shop.example", account_id="me")
    assert reused.reused and reused.id == mine.id
    with pytest.raises(KernelRefused):  # the first holder's late release must not free the second's
        await kernel.contexts.release(mine)
    assert await kernel.state_of(s.KernelUnit.CONTEXT, mine.id) == "live"
    await kernel.contexts.release(reused)

    first = await _open(kernel, "t1", "n1", identity=AGENT, site="shop.example")
    await kernel.contexts.release(first)
    second = await kernel.contexts.lease("t2", "n2", identity=AGENT, site="shop.example")
    assert not second.reused and second.id != first.id
    await kernel.contexts.release(second)
    again = await kernel.contexts.lease("t1", "n3", identity=AGENT, site="shop.example")
    assert again.reused and again.id == first.id  # its own task may take it back


@pytest.mark.asyncio
async def test_a_full_pool_evicts_an_idle_context_then_waits(store: SqliteStore, kernel: SqliteKernel) -> None:
    """SPN-113: idle contexts make room; leased ones are waited for."""

    closed: list[str] = []

    async def closer(record: ContextRecord) -> None:
        closed.append(record.id)

    kernel.contexts.closer = closer
    a = await _open(kernel, "t", "a", identity=AGENT, site="a.example")
    b = await _open(kernel, "t", "b", identity=AGENT, site="b.example")
    await kernel.contexts.release(a)
    c = await _open(kernel, "t", "c", identity=AGENT, site="c.example")
    assert closed == [a.id] and await kernel.state_of(s.KernelUnit.CONTEXT, a.id) is None

    waiter = asyncio.create_task(kernel.contexts.lease("t", "d", identity=AGENT, site="d.example"))
    await asyncio.sleep(0.05)
    assert not waiter.done()
    await kernel.contexts.release(b)
    lease = await asyncio.wait_for(waiter, 5)
    assert closed == [a.id, b.id] and not lease.reused
    await kernel.contexts.release(c)


@pytest.mark.asyncio
async def test_waiting_work_runs_in_priority_order_and_background_yields(tmp_path: Path) -> None:
    """SPN-119: the person first; background exploration yields at once."""

    async with SqliteStore(tmp_path / "s.db") as store:
        kernel = SqliteKernel(store, contexts=1, poll_s=0.02)
        background = await _open(kernel, "explore", "e", identity=AGENT, site="x.example",
                                 priority=Priority.BACKGROUND)
        order: list[str] = []

        async def want(task: str, priority: Priority) -> None:
            lease = await kernel.contexts.lease(task, task, identity=AGENT, site="y.example", priority=priority)
            order.append(task)
            await kernel.contexts.opened(lease.id)
            await kernel.contexts.release(lease)

        watch = asyncio.create_task(want("watch", Priority.UNATTENDED))
        await asyncio.sleep(0.05)
        person = asyncio.create_task(want("person", Priority.ATTENDED))
        await asyncio.sleep(0.05)
        assert await kernel.contexts.should_yield(background.id)
        await kernel.contexts.release(background)
        await asyncio.wait_for(asyncio.gather(watch, person), 10)
        assert order == ["person", "watch"]


@pytest.mark.asyncio
async def test_no_context_outlives_its_lease_by_more_than_ninety_seconds(kernel: SqliteKernel,
                                                                        clock: FakeClock) -> None:
    """SPN-121: reaped every 30 s once idle 60 s."""

    context = await _open(kernel, "t", "n", identity=AGENT, site="x.example")
    await kernel.contexts.release(context)
    clock.advance(s.constants.REAPER_UNLEASED_CLOSE_S - 1)
    assert await kernel.contexts.reap() == []
    clock.advance(1)
    assert await kernel.contexts.reap() == [context.id]
    assert s.constants.REAPER_INTERVAL_S + s.constants.REAPER_UNLEASED_CLOSE_S <= s.constants.REAPER_UNLEASED_MAX_S


@pytest.mark.asyncio
async def test_a_finished_nodes_context_is_closed_not_reused(kernel: SqliteKernel, clock: FakeClock) -> None:
    """A node that ended holds no live lease, so its context goes (SPN-121)."""

    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    await kernel.apply_node("t", "n", "ready")
    await kernel.apply_node("t", "n", "run")
    context = await _open(kernel, "t", "n", identity=AGENT, site="x.example")
    await kernel.apply_node("t", "n", "finish", to=s.NodeStatus.DONE)
    assert await kernel.contexts.reap() == []  # the page layer has 60 s to release it itself
    clock.advance(s.constants.REAPER_UNLEASED_CLOSE_S)
    assert await kernel.contexts.reap() == [context.id]
    await kernel.contexts.release(context)  # its late release is expected, not a defect
    assert await kernel.rejections() == []


@pytest.mark.asyncio
async def test_a_cancelled_tasks_context_is_never_handed_on(kernel: SqliteKernel) -> None:
    """Its half-filled page must not reach another task; its cleanup still succeeds."""

    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    context = await _open(kernel, "t", "n", identity=PERSON, site="x.example", account_id="me")
    await kernel.apply_task("t", "cancel")
    await kernel.contexts.release(context)
    with pytest.raises(SlotWaitTimeout):  # not reused: it waits for the reaper to close it
        await kernel.contexts.lease("u", "m", identity=PERSON, site="x.example", account_id="me", wait_s=1)
    assert await kernel.contexts.reap() == [context.id]
    fresh = await kernel.contexts.lease("u", "m", identity=PERSON, site="x.example", account_id="me")
    assert not fresh.reused and await kernel.rejections() == []


@pytest.mark.asyncio
async def test_the_page_states_follow_the_table(kernel: SqliteKernel) -> None:
    """SPN-88, SPN-122, SPN-124: navigation makes a new epoch; a crash loses the context."""

    lease = await kernel.contexts.lease("t", "n", identity=AGENT, site="x.example")
    context = lease.id
    with pytest.raises(s.IllegalTransition):
        await kernel.contexts.navigating(context)  # not open yet
    await kernel.contexts.opened(context)
    await kernel.contexts.navigating(context)
    first = await kernel.contexts.settled(context, url="https://x.example/a", landmark="results")
    kernel.epochs.require(context, first)
    assert kernel.epochs.route_changed(context, url="https://x.example/a", landmark="results") == first
    second = kernel.epochs.route_changed(context, url="https://x.example/b", landmark="results")
    assert second > first
    with pytest.raises(KernelRefused, match="resolve the target again"):
        kernel.epochs.require(context, first)
    await kernel.contexts.crashed(context)
    with pytest.raises(KernelRefused):
        kernel.epochs.require(context, second)
    for event in (kernel.contexts.navigating, kernel.contexts.opened):
        with pytest.raises(s.IllegalTransition):
            await event(context)
    await kernel.contexts.release(lease)  # releasing a crashed context closes it
    assert await kernel.state_of(s.KernelUnit.CONTEXT, context) is None
    with pytest.raises(s.IllegalTransition):
        await kernel.contexts.release(lease)


@pytest.mark.asyncio
async def test_a_cancelled_lease_request_keeps_no_context(store: SqliteStore, kernel: SqliteKernel) -> None:
    """A step cancelled mid-grant must not occupy a slot until the process ends."""

    blocker = FileLock(Path(f"{store.db.path}.lock"))
    assert blocker.acquire()
    task = asyncio.create_task(kernel.contexts.lease("t", "n", identity=AGENT, site="x.example"))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.01)
    blocker.release()
    blocker.close()
    with pytest.raises(asyncio.CancelledError):
        await task
    count = await store.db.read(lambda c: c.execute("SELECT count(*) FROM contexts").fetchone()[0])
    assert count == 0


@pytest.mark.asyncio
async def test_browsers_of_a_dead_run_are_killed_by_pid_and_start_time(store: SqliteStore,
                                                                       kernel: SqliteKernel) -> None:
    """SPN-121: on start, processes recorded by an earlier run are closed; others are untouched."""

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        context = await _open(kernel, "t", "n", identity=AGENT, site="x.example")
        other = await _open(kernel, "t", "m", identity=AGENT, site="y.example")
        token = process_token(child.pid)
        assert token is not None and process_token(bystander.pid) is not None

        def forge(conn) -> None:  # type: ignore[no-untyped-def]
            conn.execute("UPDATE contexts SET owner = ?, pid = ?, pid_token = ? WHERE id = ?",
                         ("0" * 32, child.pid, token, context.id))
            # A reused PID: the recorded start time no longer matches, so it must live.
            conn.execute("UPDATE contexts SET owner = ?, pid = ?, pid_token = ? WHERE id = ?",
                         ("0" * 32, bystander.pid, "another-start", other.id))

        await store.db.write(forge)
        report = await kernel.recover()
        assert report.processes_killed == 1
        assert child.wait(timeout=30) != 0
        assert bystander.poll() is None
        assert await kernel.state_of(s.KernelUnit.CONTEXT, context.id) is None
    finally:
        for process in (child, bystander):
            process.kill()
            process.wait()


@pytest.mark.asyncio
async def test_model_calls_and_site_reads_are_capped(store: SqliteStore) -> None:
    """SPN-115: at most 4 model calls per address (or the provider's lower limit), 3 reads per site."""

    kernel = SqliteKernel(store, poll_s=0.02)
    peak = {"model": 0, "limited": 0, "read": 0}
    running = dict(peak)
    filled = {kind: asyncio.Event() for kind in peak}

    async def use(kind: str, index: int) -> None:
        holder = f"{kind}{index}"
        manager = {"model": lambda: kernel.slots.model_call("api.example", holder),
                   "limited": lambda: kernel.slots.model_call("small.example", holder, provider_limit=2),
                   "read": lambda: kernel.slots.read("x.example", holder)}[kind]()
        async with manager:
            running[kind] += 1
            peak[kind] = max(peak[kind], running[kind])
            if running[kind] >= {"model": 4, "limited": 2, "read": 3}[kind]:
                filled[kind].set()
            # A slow disk admits one holder per write: hold until the pool has filled.
            await asyncio.wait_for(filled[kind].wait(), 10)
            await asyncio.sleep(0.02)
            running[kind] -= 1

    await asyncio.wait_for(asyncio.gather(*(use(k, i) for k in peak for i in range(8))), 30)
    assert peak == {"model": 4, "limited": 2, "read": 3}
    assert await store.db.read(lambda c: c.execute("SELECT count(*) FROM slots").fetchone()[0]) == 0


@pytest.mark.asyncio
async def test_cleaning_up_after_a_crash_the_reaper_saw_first_succeeds(kernel: SqliteKernel) -> None:
    """SPN-122: the reaper closes a lost context; its holder's release is then a no-op."""

    lease = await _open(kernel, "t", "n", identity=AGENT, site="x.example")
    await kernel.contexts.crashed(lease.id)
    assert await kernel.contexts.reap() == [lease.id]
    await kernel.contexts.release(lease)
    assert await kernel.rejections() == []


@pytest.mark.asyncio
async def test_a_node_gets_a_fresh_context_right_after_a_crash(kernel: SqliteKernel) -> None:
    """SPN-122: the node resumes in a fresh context without waiting for the reaper."""

    first = await _open(kernel, "t", "n", identity=PERSON, site="x.example", account_id="me")
    await kernel.contexts.crashed(first.id)
    second = await kernel.contexts.lease("t", "n", identity=PERSON, site="x.example", account_id="me", wait_s=1)
    assert not second.reused and second.id != first.id
    await kernel.contexts.release(first)  # the crashed step's cleanup
    assert await kernel.state_of(s.KernelUnit.CONTEXT, second.id) == "requested"
