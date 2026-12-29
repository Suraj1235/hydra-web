"""Compiling verified runs: parameters, lifting, plain steps, safety of what is stored (§15.2)."""

from __future__ import annotations

import pytest

from hydra_aci.core.learn import HydraLearner
from hydra_aci.core.schema import (DescriptorState, HttpBinding, NodeStatus, ParamRef, PauseKind, Rung, SideEffect,
                                   SourcePolicy, Trust, Verb, Verdict, canonical_json)
from learn_support import (BASE, FROM, SITE, captured, element, flight_evidence, flight_inputs, flight_requests,
                           parts, step, trace)

pytestmark = pytest.mark.asyncio


def learner() -> tuple[HydraLearner, object]:
    clock, store, ids = parts()
    return HydraLearner(store, clock=clock, ids=ids), store


async def test_a_verified_search_compiles_to_one_parameterised_request_command() -> None:
    """LRN-39/40/41: literals become parameters, the path lifts to L3, stored Learned and unvalidated."""

    learn, store = learner()
    commands = await learn.compile_run(trace(flight_evidence(), flight_requests(), inputs=flight_inputs()))
    [command] = [c for c in commands if c.name == "search-flights"]
    assert command.rung is Rung.L3 and command.trust is Trust.LEARNED
    assert command.validation.state is DescriptorState.CANDIDATE
    assert command.side_effect is SideEffect.READ and command.pause is None
    assert {p.name for p in command.params} == {"origin", "destination", "date"}
    assert isinstance(command.binding, HttpBinding) and "{from}" in command.binding.url
    assert {v.name for v in command.binding.derived} == {"from", "to"}  # looked up, never stored
    says = [s.say for s in command.steps]
    assert says == ['open /', 'choose {origin} in "From"', 'choose {destination} in "To"',
                    'choose {date} in "Departure date"', 'press "Search flights"']
    refs = [s.human.value for s in command.steps if s.human is not None and s.human.value is not None]
    assert refs == [ParamRef(name="origin"), ParamRef(name="destination"), ParamRef(name="date")]
    assert all(s.expect.is_exact for s in command.steps)
    stored = canonical_json(command).decode()
    assert "Zurich" not in stored and "London" not in stored and "2027-01-12" not in stored.split('"provenance"')[0]
    assert await store.get_capability(command.id) == command


async def test_nothing_is_compiled_from_a_node_that_did_not_finish() -> None:
    learn, _ = learner()
    for status in (NodeStatus.FAILED, NodeStatus.UNSURE, NodeStatus.PARTIAL):
        assert await learn.compile_run(trace(flight_evidence(), flight_requests(), inputs=flight_inputs(),
                                             status=status)) == []


async def test_dead_ends_and_retyped_fields_are_dropped() -> None:
    """LRN-39: failed steps, a page left by back and a retyped value are not part of the path."""

    wrong = element("link", "Price calendar", target="/calendar")
    evidence = [
        step(0, "open", element("document", None, target=f"{BASE}/"), url=f"{BASE}/"),
        step(1, "click", wrong, url=f"{BASE}/calendar"),
        step(2, "back", None, url=f"{BASE}/"),
        step(3, "type", FROM, name="origin", value="Zurick"),
        step(4, "click", element("button", "Nope"), verdict=Verdict.FAILED),
        step(5, "type", FROM, name="origin", value="Zurich"),
        step(6, "click", element("button", "Show offers"), url=f"{BASE}/offers"),
    ]
    learn, _ = learner()
    [command] = await learn.compile_run(trace(evidence, inputs={"origin": "Zurich"}))
    assert [s.say for s in command.steps] == ['open /', 'type {origin} into "From"', 'press "Show offers"']
    assert command.rung is Rung.L1 and command.binding is None


def add_to_cart(*, confirmed: bool) -> list:
    button = element("button", "Add to cart")
    evidence = [
        step(0, "open", element("document", None, target=f"{BASE}/product/mug"), url=f"{BASE}/product/mug"),
        step(1, "choose", element("combobox", "Quantity"), name="quantity", value=2, url=f"{BASE}/product/mug"),
        step(2, "click", button, url=f"{BASE}/cart"),
    ]
    if confirmed:
        from hydra_aci.core.schema import ActionSummary, CheckOutcome, Evidence, Observation, Rung as R, SourceRef
        from hydra_aci.core.testing.state import START

        evidence.append(Evidence(id="ev_intent_confirm_1", node="node_1", step=3, at=START, rung=R.L3,
                                 action=ActionSummary(verb="confirm", description="add to cart"),
                                 observed=Observation(kind="value", value={"record": "mug", "fields": {}}),
                                 source=SourceRef(), check=CheckOutcome()))
    return evidence


CART = captured(1, f"{BASE}/api/cart", method="POST", body={"sku": "mug", "quantity": 2},
                data={"ok": True, "count": 2}, tag="click:3")


async def test_a_write_that_was_not_read_back_is_never_compiled() -> None:
    """LRN-34."""

    learn, _ = learner()
    commands = await learn.compile_run(trace(add_to_cart(confirmed=False), [CART], inputs={"quantity": 2}))
    assert commands == []


async def test_a_confirmed_write_compiles_with_its_class_and_one_clean_run() -> None:
    """LRN-41, LRN-45: one run does not validate a learned act."""

    learn, _ = learner()
    [command] = await learn.compile_run(trace(add_to_cart(confirmed=True), [CART], inputs={"quantity": 2}))
    assert command.side_effect.is_write and command.validation.state is DescriptorState.CANDIDATE
    [run] = command.validation.runs
    assert run.verdict is Verdict.PASSED and run.pause_answered and not run.fresh_session
    assert "quantity" in {p.name for p in command.params}


async def test_a_second_clean_run_of_an_act_validates_it() -> None:
    """LRN-45: two runs, both with the pause answered, the second in a fresh session."""

    learn, store = learner()
    [first] = await learn.compile_run(trace(add_to_cart(confirmed=True), [CART], inputs={"quantity": 2}))
    again = [e.evolve(id=e.id + "_again") for e in add_to_cart(confirmed=True)]
    [second] = await learn.compile_run(trace(again, [CART], inputs={"quantity": 2}, task="task_2"))
    assert second.id == first.id
    assert second.validation.state is DescriptorState.VALIDATED, second.validation
    # the same trace seen again is not a second run
    [repeat] = await learn.compile_run(trace(again, [CART], inputs={"quantity": 2}, task="task_2"))
    assert len(repeat.validation.runs) == 2


async def test_a_path_with_a_secret_is_not_compiled() -> None:
    """Sign-in and payment are the person's: nothing with a vault handle becomes a command."""

    evidence = [
        step(0, "open", element("document", None, target=f"{BASE}/login"), url=f"{BASE}/login"),
        step(1, "type", element("textbox", "Password", attrs={"type": "password"}), name="password",
             handle="secret:flights/password", source=SourcePolicy.PERSON_SAVED),
        step(2, "click", element("button", "Sign in"), url=f"{BASE}/trips"),
    ]
    learn, _ = learner()
    assert await learn.compile_run(trace(evidence)) == []


async def test_a_clicked_result_named_after_a_value_becomes_a_choice_not_a_literal() -> None:
    """SCH-20: a step never carries a value; picking the matching result is an observe point."""

    evidence = [
        step(0, "open", element("document", None, target=f"{BASE}/"), url=f"{BASE}/"),
        step(1, "type", element("searchbox", "Search"), name="query", value="Aurora"),
        step(2, "click", element("button", "Search"), url=f"{BASE}/search?q=Aurora"),
        step(3, "click", element("link", "Aurora Mug", target="/product/aurora-mug"), url=f"{BASE}/product/aurora-mug"),
    ]
    learn, _ = learner()
    [command] = await learn.compile_run(trace(evidence, inputs={"query": "Aurora"}))
    stored = canonical_json(command).decode()
    assert "Aurora" not in stored and "aurora" not in stored
    assert any(s.observe and "{query}" in s.say for s in command.steps)
    assert command.validation.state is DescriptorState.CANDIDATE
    assert command.pause is None or command.pause.kind is not PauseKind.FINANCIAL
    assert command.site == SITE and command.steps[0].human.verb is Verb.OPEN
