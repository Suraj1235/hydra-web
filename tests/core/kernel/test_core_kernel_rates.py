"""Shared site and account buckets (§13.8.4): one rate per site across every task."""

from __future__ import annotations

from pathlib import Path

import pytest

from hydra_aci.core import schema as s
from hydra_aci.core.kernel import SqliteKernel, rate_limit_action
from hydra_aci.core.store import SqliteStore
from hydra_aci.core.testing import FakeClock

AGENT, PERSON = s.IdentityMode.AGENT, s.IdentityMode.PERSON_SESSION


@pytest.mark.asyncio
async def test_the_agent_gets_one_request_a_second_per_site(kernel: SqliteKernel) -> None:
    """SPN-109: every task's requests draw from the same bucket."""

    assert await kernel.rates.acquire("x.example", AGENT) == 0
    assert await kernel.rates.acquire("x.example", AGENT) == pytest.approx(1.0)
    assert await kernel.rates.acquire("y.example", AGENT) == 0


@pytest.mark.asyncio
async def test_the_persons_session_bursts_to_eight_and_loads_two_pages_a_second(
        kernel: SqliteKernel, clock: FakeClock) -> None:
    """SPN-109: 4 requests and 2 page loads a second, burst 8."""

    waits = [await kernel.rates.acquire("x.example", PERSON) for _ in range(10)]
    assert waits[:8] == [0.0] * 8 and waits[8:] == pytest.approx([0.25, 0.25])
    clock.advance(60)
    pages = [await kernel.rates.acquire("y.example", PERSON, page_load=True) for _ in range(4)]
    assert pages[:2] == [0.0, 0.0] and pages[2:] == pytest.approx([0.5, 0.5])


@pytest.mark.asyncio
async def test_state_changes_are_slower_per_account(kernel: SqliteKernel) -> None:
    """SPN-112: a second bucket per account for sign-ins, submits and cart changes."""

    waits = [await kernel.rates.acquire_action("x.example", "me", PERSON) for _ in range(4)]
    assert waits == pytest.approx([0, 0, 0, 5.0])
    assert await kernel.rates.acquire_action("x.example", "other", PERSON) == 0


@pytest.mark.asyncio
async def test_a_rate_limit_halves_the_rate_and_blocks_until_the_stated_time(
        kernel: SqliteKernel, clock: FakeClock) -> None:
    """SPN-116: halved for 10 minutes; other tasks wait behind the same bucket."""

    assert await kernel.rates.acquire("x.example", AGENT) == 0
    assert kernel.rates.penalize("x.example", AGENT, 30) == 30
    assert await kernel.rates.acquire("x.example", AGENT) == pytest.approx(30)
    assert await kernel.rates.acquire("x.example", AGENT) == pytest.approx(2.0)
    clock.advance(s.constants.RATE_LIMIT_HALVING_S)
    await kernel.rates.acquire("x.example", AGENT)
    assert await kernel.rates.acquire("x.example", AGENT) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_unstated_retries_double_and_give_up_after_three(kernel: SqliteKernel, clock: FakeClock) -> None:
    """SPN-116: 60 s, 120 s, 240 s; refusals of one burst count once."""

    retries = []
    for _ in range(4):
        retries.append(kernel.rates.penalize("x.example", AGENT))
        kernel.rates.penalize("x.example", AGENT)  # a second request refused in the same burst
        clock.advance(retries[-1])
    assert retries == [60, 120, 240, 480]
    assert await kernel.rates.strikes("x.example", AGENT) == 4
    assert rate_limit_action(retries[-1], attended=True, strikes=4) == "give_up"
    clock.advance(s.constants.RATE_LIMIT_HALVING_S + 1)
    assert await kernel.rates.strikes("x.example", AGENT) == 0
    assert kernel.rates.penalize("x.example", AGENT) == 60


@pytest.mark.parametrize("retry,attended,action", [
    (300, True, "wait"), (301, True, "suspend"), (3600, False, "wait"), (3601, False, "queue")])
def test_long_waits_suspend_the_attended_and_queue_the_rest(retry: float, attended: bool, action: str) -> None:
    """SPN-117: silent up to 5 minutes attended, 1 hour unattended."""

    assert rate_limit_action(retry, attended=attended, strikes=1) == action


@pytest.mark.asyncio
async def test_a_caller_already_waiting_honours_a_new_rate_limit(tmp_path: Path) -> None:
    """A second task never asks a site that has just said slow down to the first."""

    limited = []

    class LimitedWhileAsleep(FakeClock):
        async def sleep(self, seconds: float) -> None:
            await super().sleep(seconds)
            if not limited:
                limited.append(kernel.rates.penalize("x.example", AGENT, 100))

    clock = LimitedWhileAsleep()
    async with SqliteStore(tmp_path / "s.db", clock=clock) as store:
        kernel = SqliteKernel(store)
        await kernel.rates.acquire("x.example", AGENT)
        assert await kernel.rates.acquire("x.example", AGENT) == pytest.approx(101.0, abs=1.5)


@pytest.mark.asyncio
async def test_observed_rates_only_ever_lower_the_bucket(kernel: SqliteKernel) -> None:
    """SPN-110: the person's own observed rate lowers the bucket; it is never raised."""

    await kernel.rates.set_observed("slow.example", AGENT, 0.25)
    await kernel.rates.set_observed("fast.example", AGENT, 50)
    await kernel.rates.acquire("slow.example", AGENT)
    await kernel.rates.acquire("fast.example", AGENT)
    assert await kernel.rates.acquire("fast.example", AGENT) == pytest.approx(1.0)
    assert await kernel.rates.acquire("slow.example", AGENT) == pytest.approx(3.0)
    with pytest.raises(ValueError):
        await kernel.rates.set_observed("x.example", AGENT, 0)


@pytest.mark.asyncio
async def test_two_kernels_on_one_store_share_each_bucket(store: SqliteStore, kernel: SqliteKernel) -> None:
    other = SqliteKernel(store)
    assert await kernel.rates.acquire("x.example", AGENT) == 0
    assert await other.rates.acquire("x.example", AGENT) == pytest.approx(1.0)
