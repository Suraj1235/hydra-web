"""Admission keeps verification honest; verified plans with data flow become workflows (§15.2, §15.5)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from hydra_aci.core.learn import HydraLearner
from hydra_aci.core.learn.admit import Admitter
from hydra_aci.core.schema import (ActionSummary, Availability, CallOp, CheckOutcome, DescriptorState, Evidence,
                                   HttpBinding, Kind, Method, NodeStatus, Observation, OperationVerb, OutputSchema,
                                   ParamRef, PlanProgram, Rung, SideEffect, SourceRef, TaskNode, Trust,
                                   ValidationRecord, Verdict, VarRef, WorkflowBinding, GoalValue, SourcePolicy)
from hydra_aci.core.testing import make_capability, make_key, make_param
from hydra_aci.core.testing.state import START
from learn_support import parts, trace

pytestmark = pytest.mark.asyncio


def at_url(url: str, **fields):
    return make_capability(binding=HttpBinding(method=Method.GET, url=url), **fields)


async def test_recompiling_a_validated_command_keeps_it_and_a_new_request_is_not_trusted() -> None:
    _, store, _ = parts()
    admit = Admitter(store)
    command = at_url("https://flights.example/api/search?origin={origin}&destination={destination}",
                     validation=ValidationRecord(state=DescriptorState.VALIDATED))
    await store.put_capability(command)
    fresh = at_url("https://flights.example/api/search?origin={origin}&destination={destination}",
                   state=DescriptorState.CANDIDATE)
    kept = await admit.admit(fresh, at=START)
    assert kept.validation.state is DescriptorState.VALIDATED
    other = at_url("https://flights.example/api/v2/search?origin={origin}&destination={destination}",
                   state=DescriptorState.CANDIDATE)
    assert (await admit.admit(other, at=START)).binding == command.binding  # healthy: not replaced
    broken = command.evolve(validation=command.validation.evolve(demoted=True))
    await store.put_capability(broken)
    adopted = await admit.admit(other, at=START)
    assert adopted.binding == other.binding and adopted.validation.state is DescriptorState.CANDIDATE
    assert adopted.version == broken.version + 1


async def test_a_retired_command_can_be_learned_again_from_scratch() -> None:
    _, store, _ = parts()
    old = at_url("https://flights.example/api/a?origin={origin}&destination={destination}",
                 availability=Availability.RETIRED,
                 validation=ValidationRecord(state=DescriptorState.VALIDATED, rejected_repairs=5))
    await store.put_capability(old)
    new = at_url("https://flights.example/api/b?origin={origin}&destination={destination}",
                 state=DescriptorState.CANDIDATE)
    stored = await Admitter(store).admit(new, at=START)
    assert stored.availability is Availability.AVAILABLE and stored.validation.rejected_repairs == 0


async def test_a_published_contract_stays_in_front_of_a_learned_binding() -> None:
    from hydra_aci.core.schema import Source

    _, store, _ = parts()
    published = at_url("https://flights.example/v1/search?origin={origin}&destination={destination}",
                       rung=Rung.L4, source=Source.OPENAPI, trust=Trust.PUBLISHED,
                       validation=ValidationRecord(state=DescriptorState.VALIDATED))
    await store.put_capability(published)
    learned = at_url("https://flights.example/api/search?origin={origin}&destination={destination}",
                     state=DescriptorState.CANDIDATE)
    merged = await Admitter(store).admit(learned, at=START)
    assert merged.binding == published.binding and merged.trust is Trust.PUBLISHED
    assert learned.binding in [a.binding for a in merged.alternate_bindings]


def call_evidence(index: int, capability: str) -> Evidence:
    return Evidence(id=f"ev_call_{index}", node="node_1", step=index, at=START + timedelta(seconds=index),
                    rung=Rung.L3, capability=capability, action=ActionSummary(verb="call"),
                    observed=Observation(kind="response"), source=SourceRef(), check=CheckOutcome(post=Verdict.PASSED))


async def test_a_verified_plan_with_data_flow_becomes_a_workflow() -> None:
    """LRN-63/46: one command over a graph; goal values are parameters, never constants."""

    clock, store, ids = parts()
    places = make_capability(key=make_key(OperationVerb.SEARCH, "Place", "tables.example"),
                             params=(make_param("area"),), state=DescriptorState.VALIDATED,
                             output=OutputSchema(schema_={"type": "array"}))
    slots = make_capability(key=make_key(OperationVerb.SEARCH, "Slot", "tables.example"),
                            params=(make_param("place"), make_param("covers", "integer")),
                            state=DescriptorState.VALIDATED)
    for command in (places, slots):
        await store.put_capability(command)
    plan = PlanProgram(ops=(
        CallOp(cap=places.id, args={"area": ParamRef(name="area")}, bind="p"),
        CallOp(cap=slots.id, args={"place": VarRef(name="p", path=(0, "id")), "covers": ParamRef(name="covers")}),
    ))
    node = TaskNode(id="node_1", goal="book", status=NodeStatus.DONE, plan=plan,
                    inputs={"area": GoalValue(value="Indiranagar", source=SourcePolicy.GOAL),
                            "covers": GoalValue(value=4, source=SourcePolicy.GOAL)})
    run = trace([call_evidence(0, places.id), call_evidence(1, slots.id)])
    run = run.__class__(task=run.task, nodes=(node,), evidence=run.evidence, requests=())
    [workflow] = await HydraLearner(store, clock=clock, ids=ids).compile_run(run)
    assert workflow.kind is Kind.WORKFLOW and isinstance(workflow.binding, WorkflowBinding)
    assert [p.name for p in workflow.params] == ["area", "covers"]
    [edge] = workflow.binding.edges
    assert (edge.source, edge.target, dict(edge.inputs)) == ("step1", "step2", {"place": "$[0].id"})
    assert workflow.side_effect is SideEffect.READ and workflow.validation.state is DescriptorState.CANDIDATE
    assert workflow.id != slots.id
