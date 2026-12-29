"""Values bound from evidence, timed values, one run status and honest results (§17.1, §17.4)."""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest

from hydra_aci.core.ports import ExecutionContext, Fact, Sentence, WriteReply
from hydra_aci.core.schema import (PERSON, AnswerTemplate, CheckOutcome, EffectEntry, EffectState, FreshnessClass,
                                   FreshnessStatus, GoalValue, NodeStatus, OperationVerb, PauseCard, PauseReason,
                                   PauseRecord, RunStatus, SideEffect, SourcePolicy, TaskNode, TimedValue, Verdict,
                                   WallKind, WallRecord)
from hydra_aci.core.testing import (START, FakeClock, FakeModelProvider, MemoryStore, make_evidence, make_key,
                                    make_timed)
from hydra_aci.core.truth import (EvidenceGrounder, ResultBuilder, RunRecord, at_return, compose, fill_answer,
                                  person_summary)


def price(value: Any = 189, evidence: str = "ev_1", cls: FreshnessClass = FreshnessClass.PRICE,
          name: str = "price") -> TimedValue:
    return make_timed(name, value, cls, evidence=evidence)


def test_done_fills_placeholders_with_typed_values_and_names_what_is_missing() -> None:
    """SAF-97 to SAF-99: the model never writes values; a missing one is not filled."""

    best = {"price": price({"amount": 189, "currency": "CHF"}), "depart": price("14:30", name="depart")}
    filled = fill_answer(AnswerTemplate(text="{best.price} at {best.depart} to {goal.city}, seat {best.seat}"),
                         {"best": best}, {"city": GoalValue(value="Bern", source=SourcePolicy.GOAL)})
    assert filled.text == "CHF 189.00 at 14:30 to Bern, seat [not found: best.seat]"
    assert filled.missing == ("best.seat",) and len(filled.values) == 2
    literal = fill_answer(AnswerTemplate(text="{total}"), {"total": "CHF 5"})
    assert literal.missing == ("total",), "a value without evidence is never reported"
    part = fill_answer(AnswerTemplate(text="{best.price.amount}"), {"best": best})
    assert part.values[0].evidence == "ev_1" and part.text == "189"


class Pass:
    """The executor's re-read pass: the values it read again replace the stale ones."""

    def __init__(self, replaced: Mapping[str, TimedValue] | None = None, *, fails: bool = False) -> None:
        self.replaced, self.fails, self.calls = dict(replaced or {}), fails, 0

    async def reread(self, values: Any, context: Any, *, write_bound: Any = ()) -> Any:
        self.calls += 1
        if self.fails:
            raise OSError("unreachable")
        new = tuple(self.replaced.get(v.name, v) for v in values)
        return SimpleNamespace(values=new, changed=tuple((a, b) for a, b in zip(values, new) if a.value != b.value))


CONTEXT = ExecutionContext(task_id="task_1", node_id="node_1", step=1, asked_by=PERSON, attended=True)


@pytest.mark.asyncio
async def test_stale_values_go_through_the_one_re_read_pass_and_stay_stale_if_it_fails() -> None:
    """SAF-124: one pass at return; still stale stays stale."""

    clock = FakeClock()
    clock.advance(3_600)
    fresh = price(199).evolve(read_at=clock.now(), evidence="ev_new")
    read_again = await at_return([price()], clock=clock, rereader=Pass({"price": fresh}), context=CONTEXT)
    assert read_again.values[0].value == 199 and read_again.values[0].status is FreshnessStatus.FRESH
    assert read_again.values[0].fresh_until is not None and read_again.changed[0][0].value == 189
    failed = await at_return([price()], clock=clock, rereader=Pass(fails=True), context=CONTEXT)
    assert failed.values[0].status is FreshnessStatus.STALE
    bound = price(5, cls=FreshnessClass.WRITE_BOUND, name="bound")
    out = await at_return([bound], clock=clock)
    assert out.values[0].value == 5, "a write-bound value is never refreshed at return"


@pytest.mark.asyncio
async def test_a_maximum_age_reports_what_is_older_and_the_run_is_partial() -> None:
    """SAF-131."""

    clock = FakeClock()
    clock.advance(60)
    out = await at_return([price()], clock=clock, max_age_s=30)
    assert out.too_old == ("price",) and out.values[0].status is FreshnessStatus.FRESH
    result, _ = await built(RunRecord(values=[price()], nodes=[node()]), make_evidence("ev_1"), clock=clock,
                            max_age_s=30)
    assert result.status is RunStatus.PARTIAL and any(c.kind.value == "stale" for c in result.causes)


async def built(record: RunRecord, *evidence: Any, clock: FakeClock | None = None,
                rereader: Pass | None = None, max_age_s: float | None = None):
    store = MemoryStore()
    for item in evidence:
        await store.append_evidence("task_1", item)
    builder = ResultBuilder(store, clock=clock or FakeClock(), rereader=rereader)
    return await builder.build(record, context=CONTEXT, max_age_s=max_age_s), {e.id: e for e in evidence}


def node(status: NodeStatus = NodeStatus.DONE) -> TaskNode:
    return TaskNode(id="node_1", goal="find the fare", status=status)


@pytest.mark.asyncio
async def test_a_grounded_fresh_finished_run_is_verified_and_done() -> None:
    """SAF-119, SAF-120, SAF-132, SAF-133."""

    record = make_evidence("ev_1", value={"price": 189}, check=CheckOutcome(post=Verdict.PASSED))
    result, evidence = await built(RunRecord(value_seeking=True, answer_text="CHF 189", values=[price()],
                                             nodes=[node()]), record)
    assert result.status is RunStatus.VERIFIED, result.causes
    assert result.verified_as_of == START and result.answer is not None
    assert result.answer.values[0].status is FreshnessStatus.FRESH
    assert person_summary(result, evidence).splitlines()[:2] == ["done", "1 field, 1 confirmed on the page, 0 not confirmed"]


@pytest.mark.asyncio
async def test_a_value_without_a_record_or_a_goal_without_an_answer_is_never_verified() -> None:
    """SAF-125 and no invented values."""

    ghost, _ = await built(RunRecord(value_seeking=True, values=[price(evidence="ev_missing")], nodes=[node()]))
    empty, _ = await built(RunRecord(value_seeking=True, answer_text="It is done.", nodes=[node()]))
    assert ghost.status is not RunStatus.VERIFIED and empty.status is not RunStatus.VERIFIED
    missing, _ = await built(RunRecord(values=[price()], missing=["best.seat"], nodes=[node()]),
                             make_evidence("ev_1"))
    assert missing.status is RunStatus.PARTIAL
    assert any("best.seat" in c.detail for c in missing.causes)


@pytest.mark.asyncio
async def test_a_stale_value_makes_the_run_partial_and_is_dated() -> None:
    """SAF-124, SAF-134."""

    clock = FakeClock()
    clock.advance(3_600)
    result, evidence = await built(RunRecord(values=[price()], nodes=[node()]), make_evidence("ev_1"), clock=clock)
    assert result.status is RunStatus.PARTIAL
    assert "price: read 2027-01-12 13:00 UTC, stale" in person_summary(result, evidence)


def effect(state: EffectState) -> EffectEntry:
    key = make_key(OperationVerb.CREATE, "Order", "shop.example", SideEffect.FINANCIAL)
    return EffectEntry(site="shop.example", intent_id="intent_1", operation=key, at=START, state=state,
                       read_back="ev_rb" if state in (EffectState.CONFIRMED, EffectState.MISMATCH) else None,
                       cannot_undo=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("state, status", [
    (EffectState.CONFIRMED, RunStatus.VERIFIED),
    (EffectState.UNCONFIRMED, RunStatus.UNSURE),
    (EffectState.ATTEMPTING, RunStatus.UNSURE),
    (EffectState.MISMATCH, RunStatus.PARTIAL),
    (EffectState.FAILED, RunStatus.PARTIAL),
])
async def test_a_runs_status_follows_its_writes(state: EffectState, status: RunStatus) -> None:
    """SAF-119, SAF-121: verified only when every write was read back and matched."""

    result, _ = await built(RunRecord(effects=[effect(state)], nodes=[node()]))
    assert result.status is status


@pytest.mark.asyncio
async def test_pauses_declines_walls_budgets_and_waits_are_reported_as_themselves() -> None:
    """SAF-123, SAF-126, SAF-127."""

    card = PauseCard(reason=PauseReason.FINANCIAL, title="Pay", site="shop.example")
    waiting = PauseRecord(id="pause_1", task="task_1", card=card, created_at=START)
    paused, _ = await built(RunRecord(pauses=[waiting], nodes=[node(NodeStatus.PAUSED)]))
    assert paused.status is RunStatus.NEEDS_CONFIRMATION
    declined, _ = await built(RunRecord(declined=["the order"], nodes=[node()]))
    assert declined.status is RunStatus.PARTIAL
    wall = WallRecord(site="shop.example", kind=WallKind.REFUSAL, at=START, honest_route=False)
    blocked, _ = await built(RunRecord(walls=[wall], nodes=[node(NodeStatus.BLOCKED)]))
    assert blocked.status is RunStatus.BLOCKED
    spent, _ = await built(RunRecord(budgets=["wall_seconds"], nodes=[node(NodeStatus.PARTIAL)]))
    assert spent.status is RunStatus.PARTIAL and any(c.detail == "wall_seconds" for c in spent.causes)
    slowed, _ = await built(RunRecord(rate_limited_until=START, asked_by=PERSON, nodes=[node()]))
    assert slowed.status is RunStatus.PARTIAL and slowed.causes[0].retry_after == START


@pytest.mark.asyncio
async def test_prose_is_grounded_rewritten_once_and_then_left_out() -> None:
    """SAF-104, SAF-109."""

    record = make_evidence("ev_1", value={"airline": "Swiss", "hours": 11, "price": {"amount": 189, "currency": "CHF"}})
    facts = [Fact("price", price(evidence="ev_1"))]
    good = Sentence("Swiss flies it in 11 hours.", ("ev_1",))
    bad = Sentence("It costs CHF 89.", ("ev_1",))
    also = Sentence("This fare is the best.", ("ev_1",))
    model = FakeModelProvider(writes=[WriteReply((good, bad, also)),
                                      WriteReply((good, Sentence("It costs CHF 189.", ("ev_1",))))])
    fixed = await compose(facts, {"ev_1": record}, model, EvidenceGrounder(), instruction="Summarise")
    assert fixed.text == "Swiss flies it in 11 hours. It costs CHF 189." and not fixed.dropped
    assert [why for _, why in fixed.removed] == ["CHF 89 is not in the cited records"]
    stubborn = FakeModelProvider(writes=[WriteReply((bad,)), WriteReply((bad,))])
    gave_up = await compose(facts, {"ev_1": record}, stubborn, EvidenceGrounder(), instruction="Summarise")
    assert gave_up.text == "" and gave_up.dropped == ("paragraph 1 (its facts could not be confirmed)",)
    assert len(stubborn.calls) == 2, "one rewrite only"
    result, _ = await built(RunRecord(answer_text=gave_up.text, removed=gave_up.removed, dropped=gave_up.dropped,
                                      values=[price()], nodes=[node()]), record)
    assert result.status is RunStatus.PARTIAL and "removed: CHF 89" in result.answer.text
