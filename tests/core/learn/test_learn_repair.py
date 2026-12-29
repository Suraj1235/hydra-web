"""Drift per layout and repair acceptance (§15.4, LRN-51..60)."""

from __future__ import annotations

import pytest

from hydra_aci.core.learn import drift
from hydra_aci.core.learn.repair import PAUSE_HEALTH, Repairer, RepairProposal, same_function
from hydra_aci.core.ports import ElementCandidate, Snapshot
from hydra_aci.core.safety import EffectClassifier
from hydra_aci.core.schema import (DescriptorState, DriftFingerprint, DriftLevel, ElementFingerprint, ElementReading,
                                   Expectation, FormFactor, GuidedStep, HttpBinding, HumanStep, Layout,
                                   LayoutBinding, Method, OperationVerb, PageBinding, PageState, ParamRef,
                                   RequestFingerprint, SideEffect, ValidationRecord, VariantKey, Verb, Availability)
from hydra_aci.core.testing import FakePage, make_capability, make_element, make_key, make_param
from hydra_aci.core.testing.state import START
from learn_support import parts

pytestmark = pytest.mark.asyncio

WIDE = Layout(form_factor=FormFactor.WIDE, variant=VariantKey(host="shop.example", landmarks=("main",)))
NARROW = Layout(form_factor=FormFactor.NARROW, variant=VariantKey(host="m.shop.example", landmarks=("main",)))
SEARCH = make_element("button", "Search", attrs={"name": "go"})
QUERY = make_element("textbox", "Query", attrs={"name": "q"})


def steps(button=SEARCH) -> tuple[GuidedStep, ...]:
    return (GuidedStep(say="type {q}", human=HumanStep(verb=Verb.TYPE, target=QUERY, value=ParamRef(name="q")),
                       expect=Expectation(url="/x")),
            GuidedStep(say="press Search", human=HumanStep(verb=Verb.CLICK, target=button),
                       expect=Expectation(url="/results")))


def command(effect: SideEffect = SideEffect.READ, **fields):
    verb = OperationVerb.SEARCH if effect is SideEffect.READ else OperationVerb.CREATE
    record = fields.pop("validation", ValidationRecord(state=DescriptorState.VALIDATED))
    page_steps = steps()
    fingerprint = DriftFingerprint(elements=(ElementFingerprint(descriptor=SEARCH, score=1.0,
                                                                write=effect.is_write),))
    binding = LayoutBinding(layout=WIDE, binding=PageBinding(steps=tuple(s.human for s in page_steps)),
                            drift=fingerprint, validation=record)
    given = {"params": (make_param("q"),), "binding": None, "layouts": (binding,), "steps": page_steps,
             "validation": record, "drift": fingerprint, "expected": Expectation(url="/results"), **fields}
    return make_capability(key=make_key(verb, "Product", "shop.example", effect), **given)


def snapshot(*elements) -> Snapshot:
    return Snapshot(url="https://shop.example/", title="Shop", epoch=1, state=PageState.LOADED,
                    elements=tuple(ElementCandidate(handle=f"e{i}", descriptor=d) for i, d in enumerate(elements)))


async def test_drift_is_the_largest_of_element_shape_and_route_and_bound_fields_break_it() -> None:
    """LRN-53/54 boundaries .15 and .35."""

    base = command()
    assert drift.assess(base, readings=[ElementReading(recorded=1.0, best=0.9, runner_up=0.1)]).level \
        is DriftLevel.HEALTHY
    assert drift.assess(base, readings=[ElementReading(recorded=1.0, best=0.8, runner_up=0.1)]).level \
        is DriftLevel.DRIFTING
    assert drift.assess(base, readings=[ElementReading(recorded=1.0, best=0.6, runner_up=0.1)]).level \
        is DriftLevel.BROKEN
    shaped = command(drift=DriftFingerprint(requests=(RequestFingerprint(
        method=Method.GET, url="https://shop.example/api", status=200, field_paths=("$.a", "$.b"),
        bound_paths=("$.a",)),)))
    assert drift.assess(shaped, observed_fields={"$.b"}).level is DriftLevel.BROKEN
    assert drift.assess(shaped, observed_fields={"$.a", "$.b"}).level is DriftLevel.HEALTHY
    assert drift.assess(base, route_drift=True).level is DriftLevel.BROKEN


async def test_a_phone_is_compared_only_with_its_own_fingerprint_and_checks_are_kept() -> None:
    _, store, _ = parts()
    base = command()
    assert drift.fingerprint_of(base, NARROW) == base.drift
    page = FakePage(snapshot(QUERY, SEARCH))
    readings = await drift.read_elements(page, drift.fingerprint_of(base, WIDE))
    found = drift.assess(base, layout=WIDE, readings=readings)
    assert found.level is DriftLevel.HEALTHY
    gone = FakePage(snapshot(QUERY))
    missing = drift.assess(base, layout=WIDE, readings=await drift.read_elements(gone, base.drift))
    assert missing.level is DriftLevel.BROKEN
    await drift.record_check(store, base, missing, at=START, layout=WIDE)
    profile = await store.get_profile("shop.example")
    assert profile.drift_checks[-1].level is DriftLevel.BROKEN and profile.drift_checks[-1].layout == WIDE


async def test_a_repair_must_look_like_the_same_control() -> None:
    assert same_function(SEARCH, make_element("button", "search", attrs={}))
    assert same_function(SEARCH, make_element("link", "Find", attrs={"name": "go"}))
    assert not same_function(SEARCH, make_element("button", "Delete", attrs={"name": "rm"}))
    assert not same_function(make_element(name="Remove", row_key="Mug"), make_element(name="Remove", row_key="Cup"))


async def test_a_read_element_repair_is_a_new_version_and_touches_only_its_layout() -> None:
    """LRN-56/58: unique on the live page, same function, same class; previous version kept."""

    base = command()
    base = base.evolve(layouts=(*base.layouts, base.layouts[0].evolve(layout=NARROW)))
    renamed = make_element("button", "Find products", attrs={"name": "go"})
    repairer = Repairer(classifier=EffectClassifier())
    proposal = RepairProposal(elements={str(SEARCH.fingerprint): renamed}, layout=WIDE)
    decision = await repairer.propose(base, proposal, at=START, page=FakePage(snapshot(QUERY, renamed)))
    assert decision.accepted, decision.reason
    repaired = decision.capability
    assert repaired.version == base.version + 1 and repaired.steps[1].human.target == renamed
    wide, narrow = repaired.layouts
    assert wide.binding.steps[1].target == renamed and narrow.binding.steps[1].target == SEARCH
    assert repaired.validation.state is DescriptorState.VALIDATED
    assert repaired.provenance.history[-1].kind == "repair"


@pytest.mark.parametrize(("new", "why"), [
    (make_element("button", "Delete", attrs={"name": "go"}), "never widens"),
    (make_element("button", "Wishlist"), "does not do"),
])
async def test_a_repair_that_widens_or_changes_the_control_is_rejected_and_counted(new, why: str) -> None:
    repairer = Repairer(classifier=EffectClassifier())
    decision = await repairer.propose(command(), RepairProposal(elements={str(SEARCH.fingerprint): new},
                                                                layout=WIDE), at=START)
    assert not decision.accepted and why in decision.reason
    assert decision.capability.validation.rejected_repairs == 1


async def test_five_rejected_repairs_in_a_row_retire_the_command() -> None:
    repairer = Repairer(classifier=EffectClassifier())
    current = command()
    for _ in range(5):
        current = (await repairer.propose(current, RepairProposal(
            elements={str(SEARCH.fingerprint): make_element("button", "Delete")}, layout=WIDE), at=START)).capability
    assert current.availability is Availability.RETIRED


async def test_a_repaired_request_must_match_a_fresh_read_and_a_read_never_starts_writing() -> None:
    repairer = Repairer(classifier=EffectClassifier())
    base = command(binding=HttpBinding(method=Method.GET, url="https://shop.example/api/v1?q={q}"))
    moved = HttpBinding(method=Method.GET, url="https://shop.example/api/v2?q={q}")

    async def matches(repaired):
        return True, ""

    async def differs(repaired):
        return False, "price differs"

    accepted = await repairer.propose(base, RepairProposal(binding=moved), at=START, rerun=matches)
    assert accepted.accepted and accepted.capability.binding == moved
    refused = await repairer.propose(base, RepairProposal(binding=moved), at=START, rerun=differs)
    assert not refused.accepted and "price differs" in refused.reason
    assert not (await repairer.propose(base, RepairProposal(binding=moved), at=START)).accepted
    posting = HttpBinding(method=Method.POST, url="https://shop.example/api/v2")
    widened = await repairer.propose(base, RepairProposal(binding=posting), at=START, rerun=matches)
    assert not widened.accepted and "state-changing" in widened.reason


async def test_a_repaired_write_pauses_until_one_clean_run() -> None:
    """LRN-57/60: the first write through a repaired binding goes behind the unvalidated-act pause."""

    from hydra_aci.core.learn.lifecycle import after_use
    from hydra_aci.core.schema import OfferLevel, Outcome, PauseReason
    from hydra_aci.core.safety import HydraPolicy
    from hydra_aci.core.schema import PERSON

    base = command(SideEffect.REVERSIBLE)
    renamed = make_element("button", "Search", attrs={"name": "submit"})
    decision = await Repairer(classifier=EffectClassifier()).propose(
        base, RepairProposal(elements={str(SEARCH.fingerprint): renamed}, layout=WIDE), at=START)
    assert decision.accepted and decision.capability.validation.health == PAUSE_HEALTH
    policy = HydraPolicy()
    validated = decision.capability.validation.offer_level(START) is OfferLevel.VALIDATED
    assert policy.pause_for(decision.capability, validated=validated, asked_by=PERSON) \
        is PauseReason.UNVALIDATED_ACT
    clean = after_use(decision.capability, Outcome.VERIFIED, at=START)
    assert clean.validation.offer_level(START) is OfferLevel.VALIDATED


async def test_a_new_layout_is_learning_and_spends_no_repair_budget() -> None:
    """LRN-59."""

    narrow_button = make_element("button", "Search", attrs={"name": "go-mobile"})
    base = command(validation=ValidationRecord(state=DescriptorState.VALIDATED, rejected_repairs=2))
    decision = await Repairer(classifier=EffectClassifier()).propose(
        base, RepairProposal(elements={str(SEARCH.fingerprint): narrow_button}, layout=NARROW), at=START)
    assert decision.accepted and len(decision.capability.layouts) == 2
    assert decision.capability.validation.rejected_repairs == 2
    assert decision.capability.layouts[0].binding.steps[1].target == SEARCH
