"""The doc's decision latency budgets (Table 27, §13.5.4) measured on this machine.

Rules run on one thread, so they are timed in thread CPU time, which another
busy process cannot inflate. The encoder uses several threads, so tier 2 is
timed on the wall clock, against budgets with wide headroom here (the doc's
phone budgets are targets for a phone and are not measured by these tests).
"""

from __future__ import annotations

import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timezone

import pytest

from hydra_aci.core.decide.donecheck import judge
from hydra_aci.core.decide.encoder import default_encoder
from hydra_aci.core.decide.inputs import extract_inputs
from hydra_aci.core.decide.loops import choose_loop
from hydra_aci.core.decide.pagestate import classify_page
from hydra_aci.core.decide.retrieval import HybridRetriever
from hydra_aci.core.decide.rungs import choose_rung
from hydra_aci.core.ports import ElementCandidate, Snapshot
from hydra_aci.core.schema import (ElementDescriptor, Expectation, Observation, OperationVerb, PageState,
                                   PredicateOp, ValuePredicate, constants)
from hydra_aci.core.testing import make_capability, make_key

from .evalsets import catalogue, load


def percentiles(samples: Sequence[float]) -> tuple[float, float]:
    ordered = sorted(samples)
    return ordered[len(ordered) // 2], ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))]


# Windows counts thread CPU time in 15.6 ms ticks, coarser than the budgets. The wall clock is
# fine-grained there and only ever reads higher.
RULE_CLOCK = time.perf_counter if sys.platform == "win32" else time.thread_time


def cpu_ms(call: Callable[[int], object], count: int = 60) -> tuple[float, float]:
    call(0)  # compile cached patterns once
    samples = []
    for i in range(count):
        start = RULE_CLOCK()
        call(i)
        samples.append((RULE_CLOCK() - start) * 1000)
    return percentiles(samples)


async def wall_ms(call: Callable[[int], Awaitable[object]], count: int = 40) -> tuple[float, float]:
    await call(0)
    samples = []
    for i in range(count):
        start = time.perf_counter()
        await call(i)
        samples.append((time.perf_counter() - start) * 1000)
    return percentiles(samples)


def goals() -> list[str]:
    return [c["goal"] for c in load("extract_dev")["cases"]] + [c["goal"] for c in load("shortlist_dev")["cases"]]


def test_tier_one_rules_stay_under_five_ms() -> None:
    """Table 27: tier 1 p95 5 ms (goal inputs, page state, done check, rung)."""

    texts = goals()
    today = datetime(2026, 12, 29, tzinfo=timezone.utc).date()
    for text in texts:
        extract_inputs(text, today)
    snapshot = Snapshot(url="https://x.example/", title="Results", epoch=1, state=PageState.LOADED,
                        text="Results for flights. " * 2000, elements=tuple(
                            ElementCandidate(f"h{i}", ElementDescriptor(role="link", name=f"Flight {i}"))
                            for i in range(300)))
    expect = Expectation(value=ValuePredicate(op=PredicateOp.EQUALS, expected="2027-01-20"))
    commands = catalogue("shortlist_dev")
    now = datetime.now(timezone.utc)
    budget = constants.DECISION_TIER1_MS
    assert cpu_ms(lambda i: extract_inputs(texts[i % len(texts)], today), 150)[1] < budget
    assert cpu_ms(lambda i: classify_page(snapshot))[1] < budget
    assert cpu_ms(lambda i: judge(expect, Observation(kind="value", value="20 January 2027")))[1] < budget
    assert cpu_ms(lambda i: choose_rung(commands[i % len(commands)], now=now))[1] < budget


def test_the_loop_is_chosen_within_a_hundred_ms() -> None:
    """SPN-19: the chooser's budget is 100 ms."""

    texts, commands = goals(), catalogue("shortlist_dev")
    now = datetime.now(timezone.utc)
    choose = lambda i: choose_loop(texts[i % len(texts)], profile=None, commands=commands, now=now)  # noqa: E731
    assert cpu_ms(choose)[1] < constants.LOOP_CHOOSER_MS


def five_hundred_commands() -> list:  # type: ignore[type-arg]
    base = catalogue("shortlist_dev")
    out = list(base)
    for i in range(len(base), 500):
        c = base[i % len(base)]
        key = make_key(OperationVerb(c.op_key.verb), c.op_key.entity, f"s{i // len(base)}.example", c.side_effect,
                       c.op_key.distinguishing_input)
        out.append(make_capability(key=key, name=c.name, description=c.description, params=c.params, output=c.output))
    return out


@pytest.mark.asyncio
async def test_tier_two_shortlist_and_grounding_meet_their_budgets() -> None:
    """Table 27: shortlist p50 40 ms / p95 150 ms, grounding p50 30 / p95 120 (names indexed, SPN-37)."""

    if default_encoder() is None:
        pytest.skip("the e5 model is not installed")
    retriever = HybridRetriever(capabilities=five_hundred_commands())
    texts = goals()
    p50, p95 = await wall_ms(lambda i: retriever.shortlist(texts[i % len(texts)]))
    assert p50 < 40 and p95 < 150, (p50, p95)
    page = [ElementCandidate(f"h{i}", ElementDescriptor(role="link", name=f"Product {i} details"))
            for i in range(150)]
    retriever.index_elements(page)
    p50, p95 = await wall_ms(lambda i: retriever.ground(f"product {i} price", page))
    assert p50 < 30 and p95 < 120, (p50, p95)
