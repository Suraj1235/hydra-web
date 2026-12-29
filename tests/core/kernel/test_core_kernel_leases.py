"""Account write leases (§13.8.3): queue, yield, wait caps, transaction order, expiry and crashes."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from core_kernel_support import VirtualClock, account, effect
from hydra_aci.core import schema as s
from hydra_aci.core.kernel import CommitInFlight, LeaseOrderViolation, LeaseWaitTimeout, SqliteKernel
from hydra_aci.core.store import SqliteStore
from hydra_aci.core.store.filelock import FileLock
from hydra_aci.core.testing import START, FakeClock, RecordingSink


@pytest.mark.asyncio
async def test_the_suspended_holder_scenario_matches_the_in_memory_fake(kernel: SqliteKernel,
                                                                        clock: FakeClock) -> None:
    """SPN-96, SPN-99, SPN-103: the real table behaves as the port's fake does."""

    leases = kernel.leases
    assert await leases.try_acquire(account(), "t1", attended=True)
    assert await leases.try_acquire(account(), "t2", attended=True) is None
    await leases.suspend("t1")
    assert await leases.try_acquire(account(), "t2", attended=False) is None
    assert (await leases.try_acquire(account(), "t2", attended=True)).task == "t2"
    clock.advance(s.constants.LEASE_TTL_S + 1)
    assert await leases.holder(account()) is None
    with pytest.raises(s.IllegalTransition):
        await leases.release(account(), "t2")
    with pytest.raises(s.IllegalTransition):
        await leases.renew(account(), "t2")
    assert [d.event for d in await kernel.rejections()] == ["renew", "release"]


@pytest.mark.asyncio
async def test_attended_tasks_queue_ahead_then_first_come(kernel: SqliteKernel) -> None:
    """SPN-98."""

    leases = kernel.leases
    await leases.try_acquire(account(), "holder", attended=True)
    for task, attended in (("night1", False), ("screen1", True), ("night2", False), ("screen2", True)):
        assert await leases.try_acquire(account(), task, attended=attended) is None
    await leases.release(account(), "holder")
    order = []
    for _ in range(4):
        for task, attended in (("night1", False), ("night2", False), ("screen1", True), ("screen2", True)):
            if task not in order and await leases.try_acquire(account(), task, attended=attended):
                order.append(task)
                await leases.release(account(), task)
                break
    assert order == ["screen1", "screen2", "night1", "night2"]


@pytest.mark.asyncio
async def test_an_unattended_task_passed_over_three_times_heads_the_unattended_queue_only(
        kernel: SqliteKernel) -> None:
    """SPN-100: never ahead of the person at a screen."""

    leases = kernel.leases
    await leases.try_acquire(account(), "holder", attended=True)
    await leases.try_acquire(account(), "patient", attended=False)
    for index in range(3):
        await leases.try_acquire(account(), f"screen{index}", attended=True)
    for index in range(3):
        current = await leases.holder(account())
        await leases.release(account(), current.task)
        assert (await leases.try_acquire(account(), f"screen{index}", attended=True)) is not None
    row = await leases.db.read(lambda c: c.execute(
        "SELECT passed_over FROM lease_waiters WHERE task_id = 'patient'").fetchone())
    assert row[0] == 3

    await leases.try_acquire(account(), "eager", attended=False)
    await leases.try_acquire(account(), "screen3", attended=True)
    await leases.release(account(), "screen2")
    assert await leases.try_acquire(account(), "eager", attended=False) is None
    assert await leases.try_acquire(account(), "patient", attended=False) is None  # the screen is first
    assert await leases.try_acquire(account(), "screen3", attended=True) is not None


@pytest.mark.asyncio
async def test_a_waiter_that_stops_asking_loses_its_place(kernel: SqliteKernel, clock: FakeClock) -> None:
    leases = kernel.leases
    await leases.try_acquire(account(), "holder", attended=True)
    await leases.try_acquire(account(), "gone", attended=True)
    await leases.release(account(), "holder")
    assert await leases.try_acquire(account(), "later", attended=True) is None
    clock.advance(leases.stale_s + 1)
    assert await leases.try_acquire(account(), "later", attended=True) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("attended,cap", [(True, s.constants.LEASE_WAIT_ATTENDED_S),
                                          (False, s.constants.LEASE_WAIT_UNATTENDED_S)])
async def test_waiting_ends_at_the_cap_naming_the_holder(store: SqliteStore, clock: FakeClock,
                                                         sink: RecordingSink, attended: bool, cap: float,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """SPN-100: 30 minutes attended, 6 hours unattended."""

    kernel = SqliteKernel(store, events=sink, poll_s=60)
    await kernel.leases.try_acquire(account(), "holder", attended=True)
    clock_before = clock.monotonic()
    advance = clock.sleep

    async def keep_holding(seconds: float) -> None:
        # The holder renews while the waiter sleeps, however slow the disk is.
        await kernel.leases.renew(account(), "holder")
        await advance(seconds)

    monkeypatch.setattr(clock, "sleep", keep_holding)
    with pytest.raises(LeaseWaitTimeout, match="task holder has held it since") as failure:
        await kernel.leases.acquire(account(), "waiter", attended=attended)
    assert failure.value.holder is not None and failure.value.holder.task == "holder"
    assert cap <= clock.monotonic() - clock_before <= cap + 120
    assert [e.type.value for e in sink.events] == ["wait"] and "shop.example" in sink.events[0].line
    remaining = await store.db.read(lambda c: c.execute("SELECT count(*) FROM lease_waiters").fetchone()[0])
    assert remaining == 0


@pytest.mark.asyncio
async def test_a_release_wakes_a_waiter_at_once(kernel: SqliteKernel) -> None:
    await kernel.leases.try_acquire(account(), "first", attended=True)
    waiter = asyncio.create_task(kernel.leases.acquire(account(), "second", attended=True))
    await asyncio.sleep(0.05)
    assert not waiter.done()
    await kernel.leases.release(account(), "first")
    assert (await asyncio.wait_for(waiter, 5)).task == "second"


@pytest.mark.asyncio
async def test_a_cancelled_waiter_neither_waits_nor_holds(store: SqliteStore, kernel: SqliteKernel) -> None:
    """A step cancelled mid-grant must not keep the account for the life of the process.

    Another holder of the write lock stalls the grant, so the cancellation
    lands while the store's thread is about to grant the lease.
    """

    blocker = FileLock(Path(f"{store.db.path}.lock"))
    for waiting in (False, True):
        if waiting:
            await kernel.leases.try_acquire(account(), "holder", attended=True)
        assert blocker.acquire()
        task = asyncio.create_task(kernel.leases.acquire(account(), "cancelled", attended=True))
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.01)
        blocker.release()
        with pytest.raises(asyncio.CancelledError):
            await task
        holder = await kernel.leases.holder(account())
        assert holder is None or holder.task == "holder"
        assert await store.db.read(lambda c: c.execute("SELECT count(*) FROM lease_waiters").fetchone()[0]) == 0
    blocker.close()


@pytest.mark.asyncio
async def test_a_task_takes_leases_only_in_site_then_account_order(kernel: SqliteKernel) -> None:
    """SPN-101: one fixed order, so no two tasks deadlock."""

    bank, shop = account("bank.example"), account("shop.example")
    assert await kernel.leases.try_acquire(shop, "t", attended=True)
    with pytest.raises(LeaseOrderViolation, match="by site, then account"):
        await kernel.leases.try_acquire(bank, "t", attended=True)
    assert await kernel.leases.try_acquire(shop, "t", attended=True)  # re-taking what it holds is fine
    assert (await kernel.rejections())[0].target == "out of order"


@pytest.mark.asyncio
async def test_opposed_transactions_never_deadlock(store: SqliteStore, tmp_path: Path) -> None:
    """SPN-101: both finish although they name the accounts in opposite order."""

    clock = VirtualClock()
    async with SqliteStore(tmp_path / "v.db", clock=clock) as virtual:
        leases = SqliteKernel(virtual).leases
        flight, hotel = account("flights.example"), account("hotels.example")

        async def trip(task: str, accounts: list[s.AccountRef]) -> list[str]:
            taken = await leases.acquire_all(accounts, task, attended=True)
            await clock.sleep(5)
            await leases.release_task(task)
            return [lease.account.site for lease in taken]

        results = await clock.run(trip("a", [hotel, flight]), trip("b", [flight, hotel]),
                                  trip("c", [hotel, hotel, flight]))
        assert results == [["flights.example", "hotels.example"]] * 3


@pytest.mark.asyncio
async def test_a_transaction_still_collecting_yields_its_whole_set_to_the_person(tmp_path: Path) -> None:
    """SPN-102: all or nothing, then retaken from the start in order."""

    clock = VirtualClock()
    async with SqliteStore(tmp_path / "v.db", clock=clock) as store:
        leases = SqliteKernel(store).leases
        a, b = account("a.example"), account("b.example")
        await leases.try_acquire(b, "blocker", attended=True)
        history: list[tuple[str, str | None]] = []

        async def transaction() -> None:
            await leases.acquire_all([a, b], "night", attended=False)
            history.append(("night holds both", None))
            await leases.release_task("night")

        async def person() -> None:
            await clock.sleep(5)
            lease = await leases.acquire(a, "person", attended=True)
            history.append(("person took a", (await leases.holder(b)).task))
            await clock.sleep(5)
            assert lease.task == "person"
            await leases.release(a, "person")
            await leases.release(b, "blocker")

        await clock.run(transaction(), person())
        assert history == [("person took a", "blocker"), ("night holds both", None)]


@pytest.mark.asyncio
async def test_attended_transactions_do_not_take_from_each_other(kernel: SqliteKernel) -> None:
    """Otherwise two could hand the same account back and forth forever."""

    a, b = account("a.example"), account("b.example")
    await kernel.leases.try_acquire(b, "other", attended=True)
    first = asyncio.create_task(kernel.leases.acquire_all([a, b], "t1", attended=True))
    async with asyncio.timeout(5):  # t1 holds a before t2 asks, however slow the disk is
        while await kernel.leases.holder(a) is None:
            await asyncio.sleep(0.01)
    second = asyncio.create_task(kernel.leases.acquire_all([a], "t2", attended=True))
    await asyncio.sleep(0.05)
    assert (await kernel.leases.holder(a)).task == "t1" and not second.done()
    await kernel.leases.release(b, "other")
    await asyncio.wait_for(first, 5)
    await kernel.leases.release_task("t1")
    await asyncio.wait_for(second, 5)


@pytest.mark.asyncio
async def test_a_suspended_transaction_yields_all_or_nothing(store: SqliteStore, kernel: SqliteKernel) -> None:
    """SPN-102; SPN-99: it takes them again and rechecks before committing."""

    a, b = account("a.example"), account("b.example")
    await kernel.leases.acquire_all([a, b], "trip", attended=True)
    await kernel.leases.suspend("trip")
    await store.put_effect("trip", effect("i1", site="b.example"))
    assert await kernel.leases.try_acquire(a, "person", attended=True) is None  # a commit is in flight
    await store.put_effect("trip", effect("i1", site="b.example", state=s.EffectState.FAILED))
    assert await kernel.leases.try_acquire(a, "person", attended=True)
    assert await kernel.leases.holder(b) is None
    assert await kernel.leases.resume("trip") == [a, b]
    assert await kernel.leases.resume("trip") == []


@pytest.mark.asyncio
async def test_a_transaction_times_out_releasing_everything(tmp_path: Path) -> None:
    """SPN-101: the cap covers the whole set; the error names the account waited for."""

    clock = VirtualClock()
    async with SqliteStore(tmp_path / "v.db", clock=clock) as store:
        leases = SqliteKernel(store).leases
        a, b = account("a.example"), account("b.example")
        await leases.try_acquire(b, "owner", attended=True)

        async def keep() -> None:
            for _ in range(40):
                await clock.sleep(60)
                await leases.renew(b, "owner")

        async def transaction() -> str:
            with pytest.raises(LeaseWaitTimeout) as failure:
                await leases.acquire_all([a, b], "trip", attended=True)
            assert await leases.holder(a) is None
            return failure.value.account.site

        assert (await clock.run(transaction(), keep()))[0] == "b.example"


@pytest.mark.asyncio
async def test_leases_last_ten_minutes_renewed_each_minute_and_an_hour_suspended(
        store: SqliteStore, clock: FakeClock, kernel: SqliteKernel) -> None:
    """SPN-103."""

    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    lease = await kernel.leases.try_acquire(account(), "t", attended=True)
    assert lease.expires_at - lease.acquired_at == timedelta(seconds=s.constants.LEASE_TTL_S)
    for _ in range(20):
        clock.advance(s.constants.LEASE_RENEW_S)
        assert await kernel.leases.heartbeat() == 1
    assert (await kernel.leases.holder(account())).task == "t"

    await kernel.apply_task("t", "suspend")
    held = await kernel.leases.holder(account())
    assert held.suspended and held.expires_at == clock.now() + timedelta(seconds=s.constants.LEASE_SUSPENDED_HOLD_S)
    clock.advance(s.constants.LEASE_SUSPENDED_HOLD_S - 1)
    assert await kernel.leases.heartbeat() == 0  # a suspended task's hold is not extended
    assert await kernel.leases.try_acquire(account(), "u", attended=False) is None
    clock.advance(1)
    assert await kernel.leases.holder(account()) is None


@pytest.mark.asyncio
async def test_resuming_restores_the_running_lease(kernel: SqliteKernel) -> None:
    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    await kernel.leases.try_acquire(account(), "t", attended=True)
    await kernel.apply_task("t", "suspend")
    await kernel.apply_task("t", "resume")
    held = await kernel.leases.holder(account())
    assert not held.suspended and held.expires_at - held.renewed_at == timedelta(seconds=s.constants.LEASE_TTL_S)


@pytest.mark.asyncio
async def test_a_lapsed_lease_with_a_commit_in_flight_is_held_for_reconciliation(
        store: SqliteStore, kernel: SqliteKernel, clock: FakeClock) -> None:
    """SPN-122, SPN-123: expiring until the commit is read back; only its task may take it back."""

    first = await kernel.leases.try_acquire(account(), "t", attended=True)
    fence = await kernel.leases.fence(account())
    await store.put_effect("t", effect("i1"))
    with pytest.raises(CommitInFlight):
        await kernel.leases.release(account(), "t")
    assert await kernel.leases.release_task("t") == [account()]
    clock.advance(s.constants.LEASE_TTL_S + 1)
    assert await kernel.leases.reap() == 0
    assert await kernel.state_of(s.KernelUnit.LEASE, '["shop.example","me","person_session"]') == "expiring"
    assert await kernel.leases.try_acquire(account(), "u", attended=True) is None
    again = await kernel.leases.try_acquire(account(), "t", attended=True)
    assert again.state is s.LeaseState.HELD and again.acquired_at > first.acquired_at
    assert await kernel.leases.fence(account()) == fence + 1
    await store.put_effect("t", effect("i1", state=s.EffectState.CONFIRMED))
    await kernel.leases.release(account(), "t")
    assert await kernel.state_of(s.KernelUnit.LEASE, '["shop.example","me","person_session"]') == "free"


@pytest.mark.asyncio
async def test_readers_learn_another_task_is_writing(kernel: SqliteKernel) -> None:
    """SPN-97."""

    await kernel.leases.try_acquire(account(), "writer", attended=True)
    assert (await kernel.leases.write_in_progress(account(), "reader")).task == "writer"
    assert await kernel.leases.write_in_progress(account(), "writer") is None


@pytest.mark.asyncio
async def test_a_task_resumed_on_another_device_holds_no_lease_from_the_first(tmp_path: Path) -> None:
    """SPN-107: leases are the device's; the new device takes its own and rechecks."""

    checkpoint = s.Checkpoint(task="t", node="n", step=2, at=START)
    async with SqliteStore(tmp_path / "laptop.db", clock=FakeClock()) as laptop:
        await SqliteKernel(laptop).leases.try_acquire(account(), "t", attended=True)
        await laptop.save_checkpoint(checkpoint)
    async with SqliteStore(tmp_path / "phone.db", clock=FakeClock()) as phone:
        await phone.save_checkpoint(checkpoint)
        assert await SqliteKernel(phone).leases.holder(account()) is None


@pytest.mark.asyncio
async def test_an_hour_suspended_loses_the_lease_and_resume_says_so(kernel: SqliteKernel, clock: FakeClock) -> None:
    """SPN-103: past the hour it must take it again and recheck, never silently regain it."""

    await kernel.apply_task("t", "plan")
    await kernel.apply_task("t", "start")
    await kernel.leases.try_acquire(account(), "t", attended=True)
    await kernel.apply_task("t", "suspend")
    clock.advance(s.constants.LEASE_SUSPENDED_HOLD_S + 1)
    await kernel.apply_task("t", "resume")
    assert await kernel.leases.holder(account()) is None
    assert await kernel.leases.resume("t") == [account()]


@pytest.mark.asyncio
async def test_suspending_does_not_revive_a_lapsed_lease(kernel: SqliteKernel, clock: FakeClock) -> None:
    await kernel.leases.try_acquire(account(), "t", attended=True)
    clock.advance(s.constants.LEASE_TTL_S + 1)
    await kernel.leases.suspend("t")
    assert await kernel.leases.holder(account()) is None
    assert await kernel.leases.try_acquire(account(), "u", attended=False) is not None


@pytest.mark.asyncio
async def test_a_lease_retaken_by_a_live_process_is_not_freed_as_a_dead_ones(store: SqliteStore,
                                                                          kernel: SqliteKernel) -> None:
    """SPN-123: recovery frees what dead processes hold, not what a resumed task now holds here."""

    await kernel.leases.try_acquire(account(), "t", attended=True)
    await store.db.write(lambda c: c.execute("UPDATE leases SET owner = ?", ("0" * 32,)))
    assert await kernel.leases.try_acquire(account(), "t", attended=True)
    await kernel.recover()
    assert (await kernel.leases.holder(account())).task == "t"
