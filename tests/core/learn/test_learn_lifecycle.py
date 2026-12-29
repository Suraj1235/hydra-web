"""Health, demotion, retirement, validation per kind and workflow health (§15.3-15.5)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from hydra_aci.core.learn import HydraLearner
from hydra_aci.core.learn.lifecycle import add_run, after_use, validation_kind, weak_steps
from hydra_aci.core.schema import (Availability, DerivedValue, DescriptorState, Expectation, GuidedStep, HttpBinding,
                                   HumanStep, Method, OfferLevel, OperationVerb, Outcome, SideEffect, Trust,
                                   UnknownCapability, ValidationKind, ValidationRecord, ValidationRun, Verb, Verdict,
                                   WorkflowBinding, CapabilityCall)
from hydra_aci.core.testing import make_capability, make_element, make_key
from hydra_aci.core.testing.state import START
from learn_support import parts

pytestmark = pytest.mark.asyncio


def run(verdict: Verdict = Verdict.PASSED, *, fresh: bool = True, pause: bool = False, digest: str = "a",
        minutes: int = 0) -> ValidationRun:
    return ValidationRun(at=START + timedelta(minutes=minutes), verdict=verdict, fresh_session=fresh,
                         pause_answered=pause, params_digest=digest)


def candidate(**fields: object):
    return make_capability(state=DescriptorState.CANDIDATE, trust=Trust.LEARNED, **fields)


async def test_a_learned_read_is_validated_by_one_fresh_matching_run() -> None:
    """LRN-44/47: a run that needs the learning run's warm state validates nothing."""

    command = candidate()
    assert add_run(command, run(fresh=False)).validation.state is DescriptorState.CANDIDATE
    assert add_run(command, run()).validation.state is DescriptorState.VALIDATED
    assert add_run(command, run(Verdict.UNSURE)).validation.state is DescriptorState.CANDIDATE


async def test_an_act_needs_two_runs_with_the_pause_answered() -> None:
    """LRN-45."""

    command = candidate(key=make_key(OperationVerb.CREATE, "Order", side_effect=SideEffect.REVERSIBLE))
    once = add_run(command, run(pause=True, fresh=False))
    assert once.validation.state is DescriptorState.CANDIDATE
    assert add_run(once, run(pause=False)).validation.state is DescriptorState.CANDIDATE
    assert add_run(once, run(pause=True)).validation.state is DescriptorState.VALIDATED


async def test_a_request_that_looks_up_its_values_is_a_workflow_of_reads() -> None:
    """LRN-46: same values once, then different values; a hard-coded value is caught."""

    lookup = HttpBinding(method=Method.GET, url="https://flights.example/api/airports?q={origin}")
    binding = HttpBinding(method=Method.GET, url="https://flights.example/api/search?from={from}&to={destination}",
                          derived=(DerivedValue(name="from", origin="response", selector="$[0].code", request=lookup),))
    command = candidate(binding=binding)
    assert validation_kind(command) is ValidationKind.WORKFLOW_READS
    once = add_run(command, run(digest="same"))
    assert once.validation.state is DescriptorState.CANDIDATE
    assert add_run(once, run(digest="same", minutes=1)).validation.state is DescriptorState.CANDIDATE
    assert add_run(once, run(digest="other", minutes=1)).validation.state is DescriptorState.VALIDATED


async def test_a_weak_step_blocks_validation() -> None:
    """LRN-50."""

    step = GuidedStep(say="press Go", human=HumanStep(verb=Verb.CLICK, target=make_element(name="Go")))
    command = candidate(steps=(step,))
    assert weak_steps(command) == (0,)
    assert add_run(command, run()).validation.state is DescriptorState.CANDIDATE
    exact = step.evolve(expect=Expectation(url="/done"))
    assert add_run(candidate(steps=(exact,)), run()).validation.state is DescriptorState.VALIDATED


async def test_health_demotes_after_failures_and_retires_an_unvalidated_command_after_30_days() -> None:
    """LRN-61: h' = .8h + .2r; below .6 or 3 straight failures demotes; 30 days unvalidated retires."""

    command = make_capability(validation=ValidationRecord(state=DescriptorState.VALIDATED))
    at = START
    used = command
    for index in range(3):
        used = after_use(used, Outcome.FAILED, at=at + timedelta(seconds=index))
    assert round(used.validation.health, 3) == 0.41 and used.validation.demoted
    assert used.validation.offer_level(at) is OfferLevel.DEMOTED
    later = after_use(used, Outcome.FAILED, at=at + timedelta(days=31))
    assert later.availability is Availability.RETIRED and later.validation.offer_level(at + timedelta(days=31)) \
        is OfferLevel.RETIRED


async def test_one_repaired_use_drops_a_new_command_below_the_offered_line() -> None:
    used = after_use(make_capability(validation=ValidationRecord(state=DescriptorState.VALIDATED)),
                     Outcome.VERIFIED_AFTER_REPAIR, at=START)
    assert round(used.validation.health, 2) == 0.74
    assert used.validation.offer_level(START) is OfferLevel.UNVALIDATED


async def test_a_demoted_command_is_validated_again_only_by_newer_runs() -> None:
    command = add_run(candidate(), run())
    for _ in range(3):
        command = after_use(command, Outcome.FAILED, at=START + timedelta(minutes=1))
    assert command.validation.demoted
    again = add_run(command, run(minutes=2))
    assert not again.validation.demoted and again.validation.health >= 0.8
    assert again.validation.offer_level(START + timedelta(minutes=3)) is OfferLevel.VALIDATED


async def test_record_outcome_updates_the_stored_command_and_its_workflows() -> None:
    """LRN-63: a workflow is no healthier than its weakest part."""

    clock, store, ids = parts()
    part = make_capability()
    other = make_capability(key=make_key(OperationVerb.GET, "Flight"), params=())
    flow = make_capability(
        key=make_key(OperationVerb.SEARCH, "Flight", distinguishing_input="flow"), params=(),
        kind="workflow", binding=WorkflowBinding(nodes=(CapabilityCall(name="a", capability=part.id),
                                                        CapabilityCall(name="b", capability=other.id))),
        validation=ValidationRecord(state=DescriptorState.VALIDATED))
    for command in (part, other, flow):
        await store.put_capability(command)
    learner = HydraLearner(store, clock=clock, ids=ids)
    for _ in range(3):
        await learner.record_outcome(part.id, Outcome.FAILED)
    stored = await store.get_capability(flow.id)
    assert stored.validation.demoted and stored.validation.health == pytest.approx(0.8 * 0.8 * 0.8 * 0.8, abs=1e-9)
    with pytest.raises(UnknownCapability):
        await learner.record_outcome("cap_" + "0" * 32, Outcome.VERIFIED)


async def test_record_outcome_uses_the_stores_transaction_when_it_has_one(tmp_path) -> None:
    from hydra_aci.core.store import SqliteStore

    clock, _, ids = parts()
    store = SqliteStore(tmp_path / "store.db", clock=clock)
    command = make_capability(validation=ValidationRecord(state=DescriptorState.VALIDATED))
    await store.put_capability(command)
    learner = HydraLearner(store, clock=clock, ids=ids)
    updated = await learner.record_outcome(command.id, Outcome.VERIFIED)
    assert updated.validation.health == pytest.approx(0.84)
    assert (await store.get_capability(command.id)).validation.health == pytest.approx(0.84)
    await store.close()
