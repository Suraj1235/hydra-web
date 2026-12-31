"""The kernel invariants of §13.8.7 against a simulated site: one account, many concurrent tasks.

The doc requires these in CI from week 2 (SPN-129) and publishes them as a
conformance suite for any scheduler. The site re-renders its list, opens modals
and re-mounts components under the tasks and changes route; the simulated
executor follows the contract the real one must (check the epoch, then the
node's fingerprint, immediately before acting).
"""

from __future__ import annotations

import asyncio
import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from core_kernel_support import VirtualClock, account, effect
from hydra_aci.core import schema as s
from hydra_aci.core.kernel import ContextLease, ContextRecord, SqliteKernel, StaleEpoch
from hydra_aci.core.store import SqliteStore

SITE = "shop.example"
ACCOUNT = account(SITE)
PERSON, AGENT = s.IdentityMode.PERSON_SESSION, s.IdentityMode.AGENT
WRITERS, READERS = 10, 8


@dataclass
class Shop:
    """One account's cart behind a list that keeps changing."""

    url: str = f"https://{SITE}/list"
    generation: int = 0  # bumps on a re-render, a modal or a re-mount: same URL, new nodes
    writer: str | None = None
    acts: list[tuple[str, int, int]] = field(default_factory=list)  # task, resolved generation, live generation
    violations: list[str] = field(default_factory=list)
    stats: Counter[str] = field(default_factory=Counter)

    def churn(self, rng: random.Random) -> None:
        roll = rng.random()
        if roll < 0.3:
            self.generation += 1
        elif roll < 0.4:
            self.url = f"https://{SITE}/list?page={rng.randrange(5)}"

    def act(self, task: str, resolved: int) -> None:
        self.acts.append((task, resolved, self.generation))


class Errands:
    def __init__(self, kernel: SqliteKernel, store: SqliteStore, clock: VirtualClock, shop: Shop, seed: int) -> None:
        self.kernel, self.store, self.clock, self.shop = kernel, store, clock, shop
        self.rng = random.Random(seed)
        self.committing: set[str] = set()
        self.refusable: list[asyncio.Future[object]] = []
        self.released: dict[str, float] = {}

    async def _start(self, task: str) -> str:
        node = f"{task}.node"
        await self.kernel.apply_task(task, "plan")
        await self.kernel.apply_task(task, "start")
        await self.kernel.apply_node(task, node, "ready")
        await self.kernel.apply_node(task, node, "run")
        return node

    async def _finish(self, task: str, node: str) -> None:
        await self.kernel.apply_node(task, node, "finish", to=s.NodeStatus.DONE)
        await self.kernel.apply_task(task, "finish", to=s.TaskState.DONE)
        # A finished task takes no more steps. The attempt is counted when it is made: the store logs the
        # rejection even if a cancel lands while this waits for it.
        attempt = asyncio.ensure_future(self.kernel.apply_node(task, node, "run"))
        self.refusable.append(attempt)
        await asyncio.wait([attempt])

    async def _browser(self, task: str, node: str, identity: s.IdentityMode) -> ContextLease:
        lease = await self.kernel.contexts.lease(task, node, identity=identity, site=SITE, account_id="me")
        if not lease.reused:
            await self.kernel.contexts.opened(lease.id)
        self.released.pop(lease.id, None)
        self.kernel.epochs.loaded(lease.id, url=self.shop.url)
        return lease

    async def _leave(self, lease: ContextLease) -> None:
        # Shielded: a cancel landing here must not stop the hand-back halfway, or the cleanup would repeat it.
        release = asyncio.ensure_future(self.kernel.contexts.release(lease))
        try:
            await asyncio.shield(release)
        finally:
            await asyncio.wait([release])
            self.released[lease.id] = self.clock.monotonic()

    async def _act(self, task: str, node: str, lease: ContextLease, identity: s.IdentityMode,
                   hazard: str = "") -> None:
        context = lease.id
        epoch = self.kernel.epochs.current(context)
        resolved = self.shop.generation
        await self.clock.sleep(self.rng.random() * 3)
        self.shop.churn(self.rng)
        await self.kernel.assert_may_act(task, node, context_id=context)
        await self.kernel.rates.acquire(SITE, identity)
        if hazard == "route":
            self.shop.url = f"https://{SITE}/list?moved={task}"
        # Immediately before the act: the epoch, then the node itself.
        current = self.kernel.epochs.route_changed(context, url=self.shop.url)
        try:
            self.kernel.epochs.require(context, epoch)
        except StaleEpoch:
            self.shop.stats["stale_epoch"] += 1
            epoch, resolved = current, self.shop.generation
        if hazard == "render":
            self.shop.generation += 1
        if resolved != self.shop.generation:
            self.shop.stats["rerendered"] += 1
            resolved = self.shop.generation
        self.kernel.epochs.require(context, epoch)
        self.shop.act(task, resolved)

    async def write(self, task: str, attended: bool, asks_after: float = 0) -> None:
        node = await self._start(task)
        await self.clock.sleep(asks_after)
        asked = self.clock.monotonic()
        await self.kernel.leases.acquire(ACCOUNT, task, attended=attended)
        cap = s.constants.LEASE_WAIT_ATTENDED_S if attended else s.constants.LEASE_WAIT_UNATTENDED_S
        assert self.clock.monotonic() - asked <= cap
        browser: ContextLease | None = await self._browser(task, node, PERSON)
        # The order of database writes shifts the schedule, so two writers meet each hazard on their first step:
        # the route moves under one and the list re-renders under the other, and both hand over while others queue.
        hazard = {"write2": "route", "write4": "render"}.get(task, "")
        try:
            for turn in range(self.rng.randint(1, 3)):
                assert browser is not None
                await self._act(task, node, browser, PERSON, hazard if turn == 0 else "")
                pause = self.rng.choice([2, 40]) if self.rng.random() < 0.5 else 0
                if hazard and turn == 0:
                    pause = 40
                if pause:  # the person is needed; anyone at the screen may go first
                    held, browser = browser, None
                    await self._leave(held)
                    await self.kernel.apply_task(task, "suspend")
                    await self.clock.sleep(pause)
                    await self.kernel.apply_task(task, "resume")
                    if await self.kernel.leases.resume(task):
                        self.shop.stats["yielded"] += 1
                        await self.kernel.leases.acquire(ACCOUNT, task, attended=attended)
                    browser = await self._browser(task, node, PERSON)
            await self._commit(task)
        finally:
            if browser is not None:
                await self._leave(browser)
        await self.kernel.leases.release(ACCOUNT, task)
        await self._finish(task, node)

    async def _commit(self, task: str) -> None:
        self.committing.add(task)
        fence = await self.kernel.leases.fence(ACCOUNT)
        await self.kernel.begin_commit(ACCOUNT, task, effect(f"intent.{task}", SITE), fence=fence)
        held = await self.kernel.leases.holder(ACCOUNT)
        if held is None or held.task != task:
            self.shop.violations.append(f"{task} committed without the lease")
        if self.shop.writer is not None:
            self.shop.violations.append(f"{task} wrote while {self.shop.writer} was writing")
        self.shop.writer = task
        await self.clock.sleep(self.rng.random() * 2)
        self.shop.writer = None
        await self.store.put_effect(task, effect(f"intent.{task}", SITE, s.EffectState.CONFIRMED))
        self.committing.discard(task)

    async def read(self, task: str) -> None:
        node = await self._start(task)
        browser = await self._browser(task, node, AGENT)
        try:
            for _ in range(self.rng.randint(1, 3)):
                await self._act(task, node, browser, AGENT)
        finally:
            await self._leave(browser)
        await self._finish(task, node)

    async def supervised(self, task: str, work: asyncio.Future[None], cancel_after: float | None) -> str:
        if cancel_after is not None:
            await self.clock.sleep(cancel_after)
            if not work.done() and task not in self.committing:
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                if await self.kernel.state_of(s.KernelUnit.TASK, task) == s.TaskState.DONE:
                    return "done"  # it had finished; the person's cancel came too late to matter
                await self.kernel.apply_task(task, "cancel")
                return "cancelled"
        await work
        return "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_many_tasks_on_one_account_keep_every_invariant(tmp_path: Path, seed: int) -> None:
    """SPN-129: one writer, no stale handle, no orphaned browser, rejections logged, no one stuck."""

    clock = VirtualClock()
    closed: dict[str, float] = {}

    async def closer(record: ContextRecord) -> None:
        closed[record.id] = clock.monotonic()

    async with SqliteStore(tmp_path / "s.db", clock=clock) as store:
        kernel = SqliteKernel(store, contexts=3, closer=closer)
        shop = Shop()
        errands = Errands(kernel, store, clock, shop, seed)
        stop = asyncio.Event()
        upkeep = asyncio.create_task(kernel.maintain(stop))
        rng = random.Random(seed * 101)
        runs = []
        for index in range(WRITERS + READERS):
            writer = index < WRITERS
            task = f"{'write' if writer else 'read'}{index}"
            # The person cancels some: two unattended writers still queued for the account (they ask a second
            # late, so others are always ahead of them), and a few others.
            work = asyncio.ensure_future(
                errands.write(task, attended=index % 2 == 0, asks_after=1 if index in (7, 9) else 0) if writer
                else errands.read(task))
            cancel_after = 2.0 if index in (7, 9) else rng.random() * 30 if rng.random() < 0.15 else None
            runs.append(errands.supervised(task, work, cancel_after))

        outcomes = await clock.run(*runs, background=(upkeep,))

        async def idle() -> None:
            await clock.sleep(150)

        await clock.run(idle(), background=(upkeep,))
        stop.set()
        await upkeep

        assert shop.violations == []
        assert all(resolved == live for _, resolved, live in shop.acts)
        assert outcomes[7] == outcomes[9] == "cancelled" and outcomes.count("done") >= WRITERS
        assert shop.stats["stale_epoch"] and shop.stats["rerendered"] and shop.stats["yielded"]
        for context, released in errands.released.items():
            assert context in closed, f"{context} outlived its lease"
            assert closed[context] - released <= s.constants.REAPER_UNLEASED_MAX_S
        leftovers = await store.db.read(lambda c: [
            c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("leases", "lease_waiters", "contexts",
                                                                           "slot_waiters")])
        assert leftovers == [0, 0, 0, 0]
        assert all(isinstance(attempt.exception(), s.IllegalTransition) for attempt in errands.refusable)
        logged = await kernel.rejections(10_000)
        assert len(logged) == len(errands.refusable) >= WRITERS


@pytest.mark.asyncio
async def test_the_summed_request_rate_never_exceeds_the_bucket(tmp_path: Path) -> None:
    """SPN-109, SPN-118: many tasks, one bucket, through a rate limit."""

    clock = VirtualClock()
    async with SqliteStore(tmp_path / "s.db", clock=clock) as store:
        kernel = SqliteKernel(store)
        sent: list[float] = []
        limited_at: list[float] = []

        async def task(index: int) -> None:
            for step in range(4):
                await kernel.rates.acquire(SITE, PERSON)
                sent.append(clock.monotonic())
                if index == 0 and step == 1:
                    limited_at.append(clock.monotonic())
                    kernel.rates.penalize(SITE, PERSON, 20)

        await clock.run(*(task(i) for i in range(10)))
        sent.sort()
        [limit] = limited_at
        for first in range(len(sent)):
            for last in range(first, len(sent)):
                span = sent[last] - sent[first]
                assert last - first + 1 <= s.constants.PERSON_BURST + s.constants.PERSON_REQUESTS_PER_S * span + 1e-6
        assert not [t for t in sent if limit + 1e-6 < t < limit + 20 - 1e-3]
        after = [t for t in sent if t >= limit + 20 - 1e-3]
        assert all(b - a >= 2 / s.constants.PERSON_REQUESTS_PER_S - 1e-3 for a, b in zip(after, after[1:]))


@pytest.mark.asyncio
async def test_no_account_ever_has_two_write_leases(tmp_path: Path) -> None:
    """SPN-96: two processes' kernels on one store, many tasks, random holds."""

    clock = VirtualClock()
    async with SqliteStore(tmp_path / "s.db", clock=clock) as one, SqliteStore(tmp_path / "s.db",
                                                                               clock=clock) as two:
        kernels = [SqliteKernel(one), SqliteKernel(two)]
        rng = random.Random(7)
        holding: list[str] = []
        overlaps: list[tuple[str, str]] = []

        async def task(index: int) -> None:
            leases = kernels[index % 2].leases
            name = f"t{index}"
            for _ in range(3):
                await leases.acquire(ACCOUNT, name, attended=rng.random() < 0.5)
                overlaps.extend((name, other) for other in holding)
                holding.append(name)
                await clock.sleep(rng.random() * 5)
                holding.remove(name)
                await leases.release(ACCOUNT, name)

        await clock.run(*(task(i) for i in range(12)))
        assert overlaps == []
