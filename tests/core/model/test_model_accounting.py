"""The call bound n+2+e+r, usage as run cost, the second model and the scripted fake."""

from __future__ import annotations

import pytest

from hydra_aci.core.model import (CallKind, MeteredExtractor, MeteredModel, ModelOutputError, QuarantinedExtractor,
                                  ScriptedProvider, TieredModel, UsageMeter)
from hydra_aci.core.ports import ChooseRequest, ModelProvider, Option, PlanRequest
from hydra_aci.core.schema import BudgetExhaustedError, Capability, call_bound
from hydra_aci.core.testing import FakeExtractor, FakeModelProvider

pytestmark = pytest.mark.asyncio

CHOICE = '{"choice": "a", "expect": {"kind": "none", "value": "", "role": ""}}'


def plan_request(commands: tuple[Capability, ...]) -> PlanRequest:
    return PlanRequest(goal="find", capabilities=commands)


def choose_request() -> ChooseRequest:
    return ChooseRequest("which", (Option("a", "A"), Option("b", "B")))


async def test_the_bound_refuses_the_next_call(commands: tuple[Capability, ...]) -> None:
    """SPN-69/73: a node never spends past the figure stated before the run."""

    meter = UsageMeter(bound=call_bound(steps=0))  # the plan and one end check
    model = MeteredModel(ScriptedProvider(lambda prompt: "done" if prompt.kind is CallKind.PLAN else CHOICE), meter)
    await model.plan(plan_request(commands))
    await model.choose(choose_request())
    with pytest.raises(BudgetExhaustedError):
        await model.plan(plan_request(commands))
    assert meter.model_calls == 2 and meter.calls == {CallKind.PLAN: 1, CallKind.CHOOSE: 1}


async def test_a_validation_retry_and_a_failed_call_are_counted() -> None:
    meter = UsageMeter()
    model = MeteredModel(ScriptedProvider({CallKind.CHOOSE: ["nope", CHOICE, "bad", "worse"]}), meter)
    await model.choose(choose_request())
    assert meter.model_calls == 2  # the answer and its retry
    with pytest.raises(ModelOutputError):
        await model.choose(choose_request())
    assert meter.model_calls == 4 and meter.output_tokens > 0


async def test_usage_becomes_the_runs_cost(commands: tuple[Capability, ...]) -> None:
    """The doc's cost block: model calls, bound and tokens; site requests are the run's to add."""

    meter = UsageMeter(bound=5)
    scripted = ScriptedProvider({CallKind.PLAN: ["done", "done"]}, latency_ms=12)
    model = MeteredModel(scripted, meter)
    await model.plan(plan_request(commands))
    await model.plan(plan_request(commands))
    cost = meter.cost()
    assert (cost.model_calls, cost.bound, cost.requests) == (2, 5, 0)
    assert cost.input_tokens > cost.cached_input_tokens > 0  # the second call reused the prefix
    assert meter.wall_ms == 24


async def test_extractor_reads_count_against_the_same_bound() -> None:
    meter = UsageMeter(bound=2)
    provider = ScriptedProvider({CallKind.EXTRACT: ['{"value": 4}']})
    value = await MeteredExtractor(QuarantinedExtractor(provider), meter).extract("4 seats", {"type": "integer"},
                                                                                  name="seats")
    assert value == 4 and meter.calls == {CallKind.EXTRACT: 1} and meter.output_tokens > 0
    await MeteredExtractor(FakeExtractor({"x": 1}), meter).extract("x", {}, name="x")
    with pytest.raises(BudgetExhaustedError):
        await MeteredExtractor(FakeExtractor({}), meter).extract("x", {}, name="x")


async def test_the_second_model_serves_only_the_promotion_plan(commands: tuple[Capability, ...]) -> None:
    """SPN-31: every other call goes to the person's one model."""

    first = FakeModelProvider(plans=["a", "b"])
    second = FakeModelProvider(plans=["promoted"])
    tiered: ModelProvider = TieredModel(first, second)
    meter = UsageMeter()
    model = MeteredModel(tiered, meter)
    assert (await model.plan(plan_request(commands))).program == "a"
    assert (await model.promote(plan_request(commands))).program == "promoted"
    assert [kind for kind, _ in first.calls] == ["plan"] and meter.model_calls == 2
    alone = MeteredModel(TieredModel(first), meter)
    assert (await alone.promote(plan_request(commands))).program == "b"


async def test_a_scripted_provider_runs_the_real_validation_path() -> None:
    scripted = ScriptedProvider({CallKind.CHOOSE: [CHOICE]})
    reply = await scripted.choose(choose_request())
    assert reply.choice == "a" and scripted.prompts[0].kind is CallKind.CHOOSE
