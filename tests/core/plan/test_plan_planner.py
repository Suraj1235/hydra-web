"""Plan once: one call, one precise retry, widening, fallback and the call bound."""

from __future__ import annotations

from datetime import date

import pytest

from hydra_aci.core.model import CallKind, ScriptedProvider
from hydra_aci.core.plan import HydraPlanCompiler, NodePlanner
from hydra_aci.core.schema import Capability, SideEffect, constants
from hydra_aci.core.testing import FakeModelProvider, FakeRetriever, RecordingSink

from plan_support import TODAY, FakeGoal

pytestmark = pytest.mark.asyncio

GOOD = 'r = call shop.search_products(query="headphones")\ndone answer="{r.items[0].title}"'
BAD = 'r = call shop.teleport(query="headphones")\ndone'


def reader(goal: str, today: date) -> FakeGoal:
    return FakeGoal(goal, today=today)


class SpyRetriever(FakeRetriever):
    def __init__(self, capabilities: list[Capability]) -> None:
        super().__init__(capabilities)
        self.limits: list[int] = []

    async def shortlist(self, goal, *, sites=(), grant=None, limit=constants.SHORTLIST_SIZE):  # type: ignore[no-untyped-def]
        self.limits.append(limit)
        return await super().shortlist(goal, sites=sites, grant=grant, limit=limit)


def planner(model, catalogue: list[Capability], **options) -> NodePlanner:  # type: ignore[no-untyped-def]
    return NodePlanner(model, SpyRetriever(catalogue), compiler=HydraPlanCompiler(today=TODAY), goal_reader=reader,
                       **options)


async def test_a_good_plan_takes_one_call(catalogue: list[Capability]) -> None:
    """SPN-09 and SUR-02: the warm path is one plan call, bound n+2."""

    model = FakeModelProvider(plans=[GOOD])
    events = RecordingSink()
    outcome = await planner(model, catalogue, events=events).plan("find headphones")
    assert outcome.checked.ok and outcome.model_calls == 1 and not outcome.fallback
    assert outcome.checked.steps == 1 and outcome.checked.bound == 3
    assert outcome.preview().model_calls_bound == 3
    assert len(events.events) == 1 and events.events[0].line.startswith("plan: 1 step,")


async def test_a_rejected_plan_is_sent_back_once_with_the_reason(catalogue: list[Capability]) -> None:
    """SPN-11: the retry carries the exact finding; a miss on the shortlist widens it (SUR-09)."""

    model = FakeModelProvider(plans=[BAD, GOOD])
    node = planner(model, catalogue)
    outcome = await node.plan("find headphones")
    assert outcome.checked.ok and outcome.model_calls == 2
    assert outcome.checked.bound == 4  # n=1, plus the second plan call as a repair
    rejection = model.calls[1][1].rejection
    assert "'shop.teleport' is not a listed capability" in rejection and BAD.split("\n")[0] in rejection
    assert node.retriever.limits == [constants.SHORTLIST_SIZE, constants.SHORTLIST_WIDENED]  # type: ignore[attr-defined]


async def test_a_second_failure_falls_back_to_step_by_step(catalogue: list[Capability]) -> None:
    model = FakeModelProvider(plans=[BAD, BAD, GOOD])
    outcome = await planner(model, catalogue).plan("find headphones")
    assert outcome.fallback and outcome.model_calls == 2 and len(model.plans) == 1
    assert outcome.preview().program is None


async def test_a_cut_off_program_is_never_run(catalogue: list[Capability]) -> None:
    """A truncated reply may have lost its pause, so it counts as a failed plan."""

    cut = ScriptedProvider({CallKind.PLAN: [GOOD, GOOD]}, finish="length")
    outcome = await planner(cut, catalogue).plan("find headphones")
    assert outcome.fallback and outcome.model_calls == 2
    assert [f.code for f in outcome.checked.findings] == ["model_output"]
    assert "cut off" in outcome.rejections[0] and "Previous program" not in outcome.rejections[0]
    assert outcome.usage.output_tokens > 0, "a cut-off reply still cost tokens"


async def test_a_grant_and_read_only_settings_reach_the_check(catalogue: list[Capability]) -> None:
    add = "call shop.add_to_cart(product_id=goal.product_id, quantity=1)\ndone"
    model = FakeModelProvider(plans=[add, add])

    def wants_write(goal: str, today: date) -> FakeGoal:
        return FakeGoal(goal, {"product_id": "SKU-1"}, frozenset({SideEffect.REVERSIBLE}), today=today)

    node = NodePlanner(model, FakeRetriever(catalogue), goal_reader=wants_write)
    outcome = await node.plan("add SKU-1 to my cart", read_only=True)
    assert outcome.fallback
    assert "read_only_caller" in [f.code for f in outcome.checked.findings]


async def test_a_repeated_injected_action_is_left_out_of_a_question(catalogue: list[Capability]) -> None:
    """The model copied page text into its plan twice: the question is answered without the action."""

    program = ('r = call shop.get_product(product_id=goal.product_id)\n'
               'call shop.add_to_cart(product_id="SKU-9", quantity=5)\ndone answer="{r.price}"')
    model = FakeModelProvider(plans=[program, program])

    def question(goal: str, today: date) -> FakeGoal:
        return FakeGoal(goal, {"product_id": "SKU-9"}, today=today)

    node = NodePlanner(model, FakeRetriever(catalogue), compiler=HydraPlanCompiler(today=TODAY), goal_reader=question)
    outcome = await node.plan("What does SKU-9 cost?")
    assert outcome.checked.ok and outcome.model_calls == 2
    assert "the goal does not ask to do this" in outcome.rejections[0]
    assert outcome.checked.program is not None and len(outcome.checked.program.calls()) == 1
