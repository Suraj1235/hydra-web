"""Property tests of the kernel invariants: random schedules, crashes of nothing, no violations."""

from __future__ import annotations

import asyncio
import itertools
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from core_kernel_support import account, effect
from hydra_aci.core import schema as s
from hydra_aci.core.kernel import (CommitInFlight, KernelRefused, LeaseOrderViolation, NodeBudget, SqliteKernel,
                                   account_key)
from hydra_aci.core.store import SqliteStore
from hydra_aci.core.testing import FakeClock

SLOW = settings(max_examples=25, stateful_step_count=30, deadline=None, suppress_health_check=[HealthCheck.too_slow])
TASKS = st.sampled_from(["t0", "t1", "t2", "t3"])
ACCOUNTS = [account("a.example"), account("b.example")]


class Harness(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.store = SqliteStore(Path(self.tmp.name) / "s.db", clock=self.clock)
        self.kernel = SqliteKernel(self.store)

    def run(self, awaitable: Any) -> Any:
        return self.loop.run_until_complete(awaitable)

    def teardown(self) -> None:
        self.run(self.store.close())
        self.loop.close()
        self.tmp.cleanup()


class LeaseMachine(Harness):
    """Acquire, yield, suspend, lapse, commit, reconcile and cancel in any order."""

    def __init__(self) -> None:
        super().__init__()
        self.incarnation: dict[str, int] = {}
        self.committing: dict[str, str] = {}  # intent -> (the task that held the account when it sent)
        self.sent: dict[str, tuple[str, s.AccountRef]] = {}
        self.intents = itertools.count()
        self.fences: dict[str, tuple[int, str | None]] = {}

    def task(self, name: str) -> str:
        """Each name stands for a running task; a cancelled one is replaced by a new id."""

        index = self.incarnation.setdefault(name, 0)
        task = f"{name}.{index}"
        if self.run(self.kernel.state_of(s.KernelUnit.TASK, task)) is None:
            self.run(self.kernel.apply_task(task, "plan"))
            self.run(self.kernel.apply_task(task, "start"))
        return task

    def in_flight(self, task: str) -> bool:
        return any(holder == task for holder, _ in self.sent.values())

    def held(self) -> list[tuple[str, s.AccountRef]]:
        """Accounts with a running lease, and their holders: where the dangerous moves are."""

        leases = [self.run(self.kernel.leases.holder(a)) for a in ACCOUNTS]
        return [(x.task, x.account) for x in leases if x is not None and x.state is s.LeaseState.HELD]

    @rule(name=TASKS, index=st.integers(0, 1), attended=st.booleans())
    def ask(self, name: str, index: int, attended: bool) -> None:
        self.take(self.task(name), index, attended)

    def take(self, task: str, index: int, attended: bool) -> None:
        wanted = ACCOUNTS[index]
        before = self.run(self.kernel.leases.holder(wanted))
        try:
            lease = self.run(self.kernel.leases.try_acquire(wanted, task, attended=attended))
        except LeaseOrderViolation:
            later = self.run(self.kernel.leases.holder(ACCOUNTS[1]))
            assert index == 0 and later is not None and later.task == task
            return
        except KernelRefused:
            assert self.run(self.kernel.state_of(s.KernelUnit.TASK, task)) == "cancelled"
            return
        if lease is None or before is None or before.task == task:
            return
        # Taken from someone else: only from a suspended holder, only for the person, never mid-commit.
        assert attended and before.suspended and not self.in_flight(before.task)

    @rule(name=TASKS, index=st.integers(0, 1))
    def release(self, name: str, index: int) -> None:
        task = self.task(name)
        try:
            self.run(self.kernel.leases.release(ACCOUNTS[index], task))
        except CommitInFlight:
            assert self.in_flight(task)
        except s.IllegalTransition:
            holder = self.run(self.kernel.leases.holder(ACCOUNTS[index]))
            assert holder is None or holder.task != task

    @rule(name=TASKS)
    def suspend_or_resume(self, name: str) -> None:
        task = self.task(name)
        state = self.run(self.kernel.state_of(s.KernelUnit.TASK, task))
        self.run(self.kernel.apply_task(task, "resume" if state == "suspended" else "suspend"))

    @rule(name=TASKS)
    def cancel(self, name: str) -> None:
        self.run(self.kernel.apply_task(self.task(name), "cancel"))
        self.incarnation[name] += 1

    @rule(data=st.data())
    def a_holder_waits_for_the_person(self, data: st.DataObject) -> None:
        if held := self.held():
            task, _ = data.draw(st.sampled_from(held))
            if self.run(self.kernel.state_of(s.KernelUnit.TASK, task)) == "running":
                self.run(self.kernel.apply_task(task, "suspend"))

    @rule(data=st.data(), name=TASKS)
    def someone_at_the_screen_wants_a_held_account(self, data: st.DataObject, name: str) -> None:
        if held := self.held():
            _, wanted = data.draw(st.sampled_from(held))
            self.take(self.task(name), ACCOUNTS.index(wanted), attended=True)

    @rule(data=st.data(), attended=st.booleans())
    def the_sender_asks_again(self, data: st.DataObject, attended: bool) -> None:
        if self.sent:
            task, wanted = self.sent[data.draw(st.sampled_from(sorted(self.sent)))]
            self.take(task, ACCOUNTS.index(wanted), attended)

    @rule(data=st.data())
    def the_person_cancels_a_sender(self, data: st.DataObject) -> None:
        if self.sent:
            task, _ = self.sent[data.draw(st.sampled_from(sorted(self.sent)))]
            if self.run(self.kernel.state_of(s.KernelUnit.TASK, task)) != "cancelled":
                self.run(self.kernel.apply_task(task, "cancel"))
                name, index = task.split(".")
                self.incarnation[name] = max(self.incarnation[name], int(index) + 1)

    @rule(seconds=st.sampled_from([1.0, 61.0, 601.0, 3601.0]), heartbeat=st.booleans())
    def pass_time(self, seconds: float, heartbeat: bool) -> None:
        self.clock.advance(seconds)
        if heartbeat:
            self.run(self.kernel.leases.heartbeat())
        self.run(self.kernel.leases.reap())

    @rule(data=st.data())
    def send_commit(self, data: st.DataObject) -> None:
        if not (held := self.held()):
            return
        task, wanted = data.draw(st.sampled_from(held))
        holder = self.run(self.kernel.leases.holder(wanted))
        allowed = (self.run(self.kernel.state_of(s.KernelUnit.TASK, task)) == "running" and not holder.suspended
                   and not self.in_flight(task))
        intent = f"i{next(self.intents)}"
        try:
            self.run(self.kernel.begin_commit(wanted, task, effect(intent, wanted.site)))
        except KernelRefused:
            assert not allowed
            return
        assert allowed
        self.sent[intent] = (task, wanted)

    @rule(name=TASKS, index=st.integers(0, 1))
    def commit_without_the_lease(self, name: str, index: int) -> None:
        task, wanted = self.task(name), ACCOUNTS[index]
        holder = self.run(self.kernel.leases.holder(wanted))
        if holder is not None and holder.task == task and holder.state is s.LeaseState.HELD:
            return
        with pytest.raises(KernelRefused):
            self.run(self.kernel.begin_commit(wanted, task, effect(f"i{next(self.intents)}", wanted.site)))

    @rule(data=st.data(), landed=st.booleans())
    def reconcile(self, data: st.DataObject, landed: bool) -> None:
        if not self.sent:
            return
        intent = data.draw(st.sampled_from(sorted(self.sent)))
        task, wanted = self.sent.pop(intent)
        state = s.EffectState.CONFIRMED if landed else s.EffectState.FAILED
        self.run(self.store.put_effect(task, effect(intent, wanted.site, state)))

    @invariant()
    def nobody_writes_an_account_with_a_commit_in_flight(self) -> None:
        for task, wanted in self.sent.values():
            holder = self.run(self.kernel.leases.holder(wanted))
            assert holder is not None and holder.task == task, (task, wanted.site, holder)

    @invariant()
    def every_new_holder_has_a_higher_fence(self) -> None:
        for wanted in ACCOUNTS:
            key = account_key(wanted)
            fence = self.run(self.kernel.leases.fence(wanted))
            holder = self.run(self.kernel.leases.holder(wanted))
            now = holder.task if holder else None
            last_fence, last_task = self.fences.get(key, (0, None))
            assert fence >= last_fence
            if now is not None and last_task not in (None, now):
                assert fence > last_fence
            self.fences[key] = (fence, now or last_task)


class StateMachine(Harness):
    """Any event sequence: states only ever move along the tables, and every refusal is logged."""

    @initialize()
    def start(self) -> None:
        self.model = {("task", "t"): "created", ("node", "n"): "pending", ("node", "m"): "pending"}
        self.refused = 0

    @rule(event=st.sampled_from(sorted({e for _, e in s.TRANSITIONS[s.KernelUnit.TASK]})),
          to=st.sampled_from([None, "done", "partial", "failed", "running"]))
    def task_event(self, event: str, to: str | None) -> None:
        current = self.model[("task", "t")]
        try:
            expected = s.next_state(s.KernelUnit.TASK, current, event, to)
        except s.IllegalTransition:
            expected = None
        try:
            got = self.run(self.kernel.apply_task("t", event, to=None if to is None else s.TaskState(to)))
        except s.IllegalTransition:
            assert expected is None
            self.refused += 1
            return
        assert got == expected
        self.model[("task", "t")] = expected
        if expected in ("done", "partial", "failed", "cancelled"):
            for key, state in self.model.items():
                if key[0] == "node" and state != "pending" and not s.NodeStatus(state).terminal:
                    self.model[key] = "partial"

    @rule(node=st.sampled_from(["n", "m"]),
          event=st.sampled_from(sorted({e for _, e in s.TRANSITIONS[s.KernelUnit.NODE]})),
          to=st.sampled_from([None, "done", "partial", "unsure", "blocked", "failed"]))
    def node_event(self, node: str, event: str, to: str | None) -> None:
        current = self.model[("node", node)]
        over = self.model[("task", "t")] in ("done", "partial", "failed", "cancelled")
        try:
            expected = None if over and event != "cancel" else s.next_state(s.KernelUnit.NODE, current, event, to)
        except s.IllegalTransition:
            expected = None
        try:
            got = self.run(self.kernel.apply_node("t", node, event, to=None if to is None else s.NodeStatus(to)))
        except (s.IllegalTransition, KernelRefused):
            assert expected is None
            self.refused += 1
            return
        assert got == expected
        self.model[("node", node)] = expected

    @invariant()
    def states_and_defects_match_the_model(self) -> None:
        for (unit, unit_id), state in self.model.items():
            stored = self.run(self.kernel.state_of(s.KernelUnit(unit), unit_id))
            assert stored == state or (stored is None and state in ("created", "pending"))
        assert len(self.run(self.kernel.rejections(1000))) == self.refused


TestLeases = LeaseMachine.TestCase
TestLeases.settings = settings(SLOW, max_examples=40, stateful_step_count=40)
TestStates = StateMachine.TestCase
TestStates.settings = SLOW


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(st.one_of(st.tuples(st.just("send"), st.floats(0, 3)),
                          st.tuples(st.just("limited"), st.floats(0, 30))), max_size=30))
def test_no_window_of_requests_exceeds_the_bucket(ops: list[tuple[str, float]]) -> None:
    """SPN-109: burst plus rate x window, and nothing inside a rate limit's wait."""

    loop = asyncio.new_event_loop()
    with tempfile.TemporaryDirectory() as tmp:
        clock = FakeClock()
        store = SqliteStore(Path(tmp) / "s.db", clock=clock)
        kernel = SqliteKernel(store)
        sent: list[float] = []
        blocked: list[tuple[float, float]] = []
        for op, value in ops:
            if op == "limited":
                kernel.rates.penalize("x.example", s.IdentityMode.PERSON_SESSION, value)
                blocked.append((clock.monotonic(), clock.monotonic() + value))
                continue
            clock.advance(value)
            loop.run_until_complete(kernel.rates.acquire("x.example", s.IdentityMode.PERSON_SESSION))
            sent.append(clock.monotonic())
        loop.run_until_complete(store.close())
    loop.close()
    for first, last in itertools.combinations_with_replacement(range(len(sent)), 2):
        span = sent[last] - sent[first]
        assert last - first + 1 <= s.constants.PERSON_BURST + s.constants.PERSON_REQUESTS_PER_S * span + 1e-3
    for start, end in blocked:
        assert not [t for t in sent if start < t < end - 1e-3]


@settings(max_examples=200, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(["call", "step", "hold", "unhold", "tick", "carve", "close"]),
                          st.integers(0, 3), st.floats(0, 100)), max_size=40))
def test_budgets_never_overspend_and_account_for_every_second(ops: list[tuple[str, int, float]]) -> None:
    """SPN-06, SPN-72: bounded calls and steps; active plus waited equals elapsed."""

    clock = FakeClock()
    root = NodeBudget("root", s.Budget(wall_seconds=500, model_calls=12, steps=8), clock)
    meters = [(root, 0.0)]
    for op, pick, value in ops:
        meter, _ = meters[pick % len(meters)]
        if op == "call":
            try:
                meter.charge_model_call("write")
            except s.BudgetExhaustedError:
                pass
        elif op == "step":
            try:
                meter.charge_step()
            except s.BudgetExhaustedError:
                pass
        elif op == "hold":
            meter.hold("x")
        elif op == "unhold":
            meter.unhold("x")
        elif op == "tick":
            clock.advance(value)
        elif op == "carve" and len(meters) < 6:
            meters.append((meter.carve(f"c{len(meters)}", s.Budget(wall_seconds=value + 1)), clock.monotonic()))
        elif op == "close" and meter is not root:
            meter.close()
        for child, born in meters:
            usage = child.usage
            assert abs(usage.active_seconds + usage.waited_seconds - (clock.monotonic() - born)) < 1e-6
            assert child.budget.model_calls is None or usage.model_calls <= child.budget.model_calls
            assert child.budget.steps is None or usage.steps <= child.budget.steps
            assert child.remaining_seconds() >= 0
            if child.parent is not None:
                assert usage.model_calls <= child.parent.usage.model_calls
                assert child.budget.wall_seconds <= 500
