"""The last gate before a commit leaves (§13.8.3, §14.7): the lease and the ledger in one step."""

from __future__ import annotations

from pathlib import Path

import pytest

from core_kernel_support import account, effect
from hydra_aci.core import schema as s
from hydra_aci.core.kernel import KernelRefused, SqliteKernel
from hydra_aci.core.store import SqliteStore, StoreConflict
from hydra_aci.core.testing import FakeClock, RecordingSink

ACCOUNT = account()


async def _running(kernel: SqliteKernel, task: str) -> None:
    await kernel.apply_task(task, "plan")
    await kernel.apply_task(task, "start")


@pytest.mark.asyncio
async def test_a_commit_is_ledgered_only_while_its_task_holds_the_account(store: SqliteStore,
                                                                         kernel: SqliteKernel,
                                                                         clock: FakeClock,
                                                                         sink: RecordingSink) -> None:
    """SPN-96, EXE-87: no lease, another's lease, a suspended or lapsed one: nothing is ledgered."""

    for task in ("t", "u"):
        await _running(kernel, task)
    with pytest.raises(KernelRefused, match="write lease"):
        await kernel.begin_commit(ACCOUNT, "t", effect("i1"))
    await kernel.leases.try_acquire(ACCOUNT, "u", attended=True)
    with pytest.raises(KernelRefused, match="write lease"):
        await kernel.begin_commit(ACCOUNT, "t", effect("i1"))
    await kernel.leases.release(ACCOUNT, "u")

    await kernel.leases.try_acquire(ACCOUNT, "t", attended=True)
    await kernel.leases.suspend("t")  # the lease waits for the person
    with pytest.raises(KernelRefused, match="write lease"):
        await kernel.begin_commit(ACCOUNT, "t", effect("i1"))
    await kernel.leases.resume("t")
    clock.advance(s.constants.LEASE_TTL_S + 1)
    with pytest.raises(KernelRefused, match="write lease"):
        await kernel.begin_commit(ACCOUNT, "t", effect("i1"))
    assert await store.effects("t") == []
    assert [d.event for d in await kernel.rejections()] == ["commit"] * 4
    assert [e.type.value for e in sink.events] == ["rejected"] * 4

    await kernel.leases.try_acquire(ACCOUNT, "t", attended=True)
    clock.advance(s.constants.LEASE_TTL_S - 1)
    await kernel.begin_commit(ACCOUNT, "t", effect("i1"))
    held = await kernel.leases.holder(ACCOUNT)
    assert held is not None and held.expires_at == clock.now() + (held.expires_at - held.renewed_at)
    assert (await store.effect_by_intent("i1")).state is s.EffectState.ATTEMPTING
    clock.advance(s.constants.LEASE_TTL_S + 1)  # in flight: held for reconciliation, never taken
    assert await kernel.leases.try_acquire(ACCOUNT, "u", attended=True) is None


@pytest.mark.asyncio
async def test_no_task_sends_a_second_commit_before_reading_the_first(store: SqliteStore,
                                                                     kernel: SqliteKernel) -> None:
    """EXE-139, BUILD decision 9."""

    await _running(kernel, "t")
    shop, bank = account("shop.example"), account("bank.example")
    await kernel.leases.acquire_all([shop, bank], "t", attended=True)
    await kernel.begin_commit(bank, "t", effect("i1", "bank.example"))
    with pytest.raises(StoreConflict, match="read back"):
        await kernel.begin_commit(bank, "t", effect("i1", "bank.example"))
    with pytest.raises(KernelRefused, match="not read back"):
        await kernel.begin_commit(shop, "t", effect("i2"))
    await store.put_effect("t", effect("i1", "bank.example", s.EffectState.CONFIRMED))
    await kernel.begin_commit(shop, "t", effect("i2"))


@pytest.mark.asyncio
async def test_a_moved_fence_sends_the_writer_back_to_its_duplicate_check(kernel: SqliteKernel) -> None:
    """SPN-99: someone else held the account since the check, even if it is ours again."""

    await _running(kernel, "t")
    await _running(kernel, "u")
    await kernel.leases.try_acquire(ACCOUNT, "t", attended=True)
    checked = await kernel.leases.fence(ACCOUNT)
    await kernel.apply_task("t", "suspend")
    assert await kernel.leases.try_acquire(ACCOUNT, "u", attended=True)
    await kernel.leases.release(ACCOUNT, "u")
    await kernel.apply_task("t", "resume")
    assert await kernel.leases.resume("t") == [ACCOUNT]
    await kernel.leases.try_acquire(ACCOUNT, "t", attended=True)
    with pytest.raises(KernelRefused, match="duplicate check"):
        await kernel.begin_commit(ACCOUNT, "t", effect("i1"), fence=checked)
    await kernel.begin_commit(ACCOUNT, "t", effect("i1"), fence=await kernel.leases.fence(ACCOUNT))


@pytest.mark.asyncio
async def test_a_cancelled_suspended_or_unstarted_task_sends_nothing(store: SqliteStore,
                                                                    kernel: SqliteKernel) -> None:
    """SPN-89: refused at the ledger too, so a writer racing a cancel cannot send."""

    await _running(kernel, "t")
    await kernel.leases.try_acquire(ACCOUNT, "t", attended=True)
    await kernel.apply_task("t", "suspend")
    with pytest.raises(StoreConflict, match="suspended"):
        await store.put_effect("t", effect("i1"))
    with pytest.raises(KernelRefused, match="suspended"):
        await kernel.begin_commit(ACCOUNT, "t", effect("i1"))
    await kernel.apply_task("t", "cancel")
    with pytest.raises(StoreConflict, match="cancelled"):
        await store.put_effect("t", effect("i1"))
    await kernel.apply_task("u", "plan")
    with pytest.raises(StoreConflict, match="planned"):
        await store.put_effect("u", effect("i2"))
    assert await store.effects("t") == [] and await store.effects("u") == []
    # A commit already sent may still be read back after the task ended.
    await _running(kernel, "v")
    await store.put_effect("v", effect("i3"))
    await kernel.apply_task("v", "cancel")
    await store.put_effect("v", effect("i3", state=s.EffectState.CONFIRMED))


@pytest.mark.asyncio
async def test_a_commit_must_start_as_attempting_on_the_leased_site(kernel: SqliteKernel) -> None:
    await _running(kernel, "t")
    await kernel.leases.try_acquire(ACCOUNT, "t", attended=True)
    for bad in (effect("i1", state=s.EffectState.CONFIRMED), effect("i1", "bank.example")):
        with pytest.raises(ValueError, match="leased account"):
            await kernel.begin_commit(ACCOUNT, "t", bad)


@pytest.mark.asyncio
async def test_a_task_is_told_of_every_lease_it_lost(kernel: SqliteKernel, clock: FakeClock) -> None:
    """SPN-99: lapsed renewals are reported at resume, not silently forgotten."""

    await _running(kernel, "t")
    await kernel.leases.try_acquire(ACCOUNT, "t", attended=True)
    clock.advance(s.constants.LEASE_TTL_S + 1)
    assert await kernel.leases.holder(ACCOUNT) is None
    assert await kernel.leases.resume("t") == [ACCOUNT]


@pytest.mark.asyncio
async def test_sealed_stores_run_the_same_kernel(tmp_path: Path, clock: FakeClock) -> None:
    """§14.6.4: state changes rewrite sealed task and node records."""

    async with SqliteStore(tmp_path / "s.db", clock=clock, key=bytes(32)) as store:
        kernel = SqliteKernel(store)
        await store.put_task(s.TaskRecord(id="t", goal="g", created_at=clock.now(), updated_at=clock.now()))
        await store.put_node("t", s.TaskNode(id="n", goal="x"))
        await _running(kernel, "t")
        await kernel.apply_node("t", "n", "ready")
        assert (await store.get_task("t")).state is s.TaskState.RUNNING
        assert (await store.get_node("n")).status is s.NodeStatus.READY
        assert await kernel.state_of(s.KernelUnit.NODE, "n") == "ready"
