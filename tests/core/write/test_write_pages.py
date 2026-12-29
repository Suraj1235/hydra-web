"""Page writes: the form filled, one commit click under the armed gate, and the gate's refusals."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

import pytest

from hydra_aci.core.ports import (BoundArg, CapturedRequest, ElementCandidate, ExecutionContext, OutgoingRequest,
                                  Snapshot)
from hydra_aci.core.safety import CommitGate, GuardedRequest, HydraPolicy
from hydra_aci.core.schema import (PERSON, Capability, Decision, DescriptorState, ElementDescriptor, Expectation,
                                   GuidedStep, HumanStep, OperationVerb, PageState, ParamRef, ShapePredicate,
                                   SideEffect, SourcePolicy, Verb, WriteState)
from hydra_aci.core.testing import (FakeClock, FakePage, FakePauseChannel, MemoryLeases, MemoryStore, SequentialIds,
                                    make_capability, make_key, make_param)
from hydra_aci.core.write import ApprovalDesk, AutoSender, HydraWriter, PageQuoter, Quote, StepSender

PLACE = "https://shop.example/place"


def element(role: str, name: str, handle: str) -> ElementCandidate:
    return ElementCandidate(handle=handle, descriptor=ElementDescriptor(role=role, name=name))


def checkout() -> Capability:
    address = HumanStep(verb=Verb.TYPE, target=ElementDescriptor(role="textbox", name="Address"),
                        value=ParamRef(name="address"))
    place = HumanStep(verb=Verb.CLICK, target=ElementDescriptor(role="button", name="Place order"))
    return make_capability(
        key=make_key(OperationVerb.CREATE, "Order", "shop.example", SideEffect.FINANCIAL), name="checkout",
        params=(make_param("address", policy=SourcePolicy.PERSON_SAVED),), binding=None,
        state=DescriptorState.CANDIDATE,
        steps=(GuidedStep(say="type the address", human=address),
               GuidedStep(say="place the order", human=place,
                          expect=Expectation(region_text=("main", "Thank you")))))


class FormReader:
    """What page/ would provide: the request the commit button's form would send."""

    async def quote(self, capability: Capability, args: Mapping[str, BoundArg], context: ExecutionContext) -> Quote:
        fields = {"$.address": args["address"].value}
        return Quote(requests=(GuardedRequest(method="POST", url_pattern=PLACE, body_fields=fields),))


def shop_page(gate: CommitGate, *, extra: Mapping[str, str] | None = None, status: int = 200) -> FakePage:
    page = FakePage(Snapshot(url="https://shop.example/checkout", title="Checkout", epoch=1, state=PageState.LOADED,
                             text="Total CHF 24.00", elements=(element("textbox", "Address", "e1"),
                                                               element("button", "Place order", "e2"))))

    def on_act(fake: FakePage, step: HumanStep, handle: str | None) -> None:
        if step.verb is not Verb.CLICK:
            return
        body = urlencode({"address": "Seeweg 4", **(extra or {})}).encode()
        request = OutgoingRequest(method="POST", url=PLACE, body=body,
                                  headers={"content-type": "application/x-www-form-urlencoded"})
        held = not gate.check(request).allow
        fake.requests.append(CapturedRequest(id=f"r{len(fake.requests) + 1}", method="POST", url=PLACE,
                                             status=None if held else status, held=held))
        if not held and status == 200:
            fake.snapshot_value = Snapshot(url=PLACE, title="Done", epoch=2, state=PageState.LOADED,
                                           text="Thank you. Order SM-1")

    page.on_act = on_act
    return page


async def commit(extra: Mapping[str, str] | None = None,
                 status: int = 200) -> tuple[Any, FakePage, MemoryStore, str]:
    clock, ids, store = FakeClock(), SequentialIds(), MemoryStore()
    gate = CommitGate(clock=clock)
    page = shop_page(gate, extra=extra, status=status)
    channel = FakePauseChannel([Decision.APPROVE], clock=clock)
    writer = HydraWriter(
        ledger=store, evidence=store, leases=MemoryLeases(clock), policy=HydraPolicy(clock=clock),
        desk=ApprovalDesk(store, clock=clock, ids=ids, channel=channel),
        sender=AutoSender(step=StepSender(clock=clock, ids=ids)), clock=clock, ids=ids,
        quoter=PageQuoter(clock=clock, ids=ids, requests=FormReader()))
    capability = checkout()
    context = ExecutionContext(task_id="task_1", node_id="node_1", step=1, asked_by=PERSON, attended=True,
                               page=page, gate=gate)
    args = {"address": BoundArg("Seeweg 4", SourcePolicy.PERSON_SAVED)}
    prepared = await writer.prepare(capability, args, context)
    assert [a[0].verb for a in page.acts] == [Verb.TYPE], "prepare fills the form and clicks nothing that commits"
    assert prepared.quote.value("total") == {"amount": 24.0, "currency": "CHF"}
    approval, _ = await writer.ask_person(prepared, context)
    assert approval is not None
    result = await writer.commit(prepared, approval, context)
    return result, page, store, prepared.intent_id


@pytest.mark.asyncio
async def test_a_page_write_fills_the_form_then_clicks_once_under_the_armed_gate() -> None:
    result, page, store, intent = await commit()
    assert result.state is WriteState.CONFIRMED, result.detail
    assert [r.held for r in page.requests] == [False]
    entry = await store.effect_by_intent(intent)
    assert entry is not None and entry.state.value == "confirmed"


@pytest.mark.asyncio
async def test_a_field_the_person_did_not_approve_is_held_and_nothing_is_sent() -> None:
    """SAF-48: an add-on slipped into the request never leaves."""

    result, page, store, intent = await commit(extra={"protection": "1"})
    assert result.state is WriteState.FAILED and "nothing" in result.detail
    assert [r.held for r in page.requests] == [True]
    entry = await store.effect_by_intent(intent)
    assert entry is not None and entry.state.value == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("status, state", [(422, WriteState.FAILED), (500, WriteState.UNCONFIRMED),
                                           (409, WriteState.UNCONFIRMED)])
async def test_a_page_refusal_is_failed_and_a_doubtful_answer_unconfirmed(status: int, state: WriteState) -> None:
    """EXE-53: only a clear refusal is 'it did not happen'."""

    result, page, _, _ = await commit(status=status)
    assert result.state is state, result.detail
    assert sum(1 for step, _, _ in page.acts if step.verb is Verb.CLICK) == 1


@pytest.mark.asyncio
async def test_a_validated_reversible_write_from_the_person_needs_no_card() -> None:
    """BUILD: no pause for a validated reversible command from the person's own goal."""

    from hydra_aci.core.schema import BodyTemplate, HttpBinding, Method
    from hydra_aci.core.testing import FakeEgress
    from hydra_aci.core.write import HttpSender

    clock, ids, store = FakeClock(), SequentialIds(), MemoryStore()
    egress = FakeEgress()
    egress.add_json("https://shop.example/api/favourites", {"id": "f1"}, method="POST", status=201)
    favourite = make_capability(
        key=make_key(OperationVerb.CREATE, "Favourite", "shop.example", SideEffect.REVERSIBLE), name="save-favourite",
        params=(make_param("sku"),), binding=HttpBinding(method=Method.POST, url="https://shop.example/api/favourites",
                                                          body=BodyTemplate(template={"sku": "{sku}"})),
        expected=Expectation(response=ShapePredicate(status=(201,))))
    writer = HydraWriter(ledger=store, evidence=store, leases=MemoryLeases(clock), policy=HydraPolicy(clock=clock),
                         desk=ApprovalDesk(store, clock=clock, ids=ids),
                         sender=AutoSender(http=HttpSender(egress, clock=clock, ids=ids)), clock=clock, ids=ids)
    context = ExecutionContext(task_id="task_1", node_id="node_1", step=1, asked_by=PERSON, attended=True,
                               gate=CommitGate(clock=clock))
    prepared = await writer.prepare(favourite, {"sku": BoundArg("mug", SourcePolicy.GOAL)}, context)
    assert writer.needs_pause(prepared, context) is None
    result = await writer.commit_unprompted(prepared, context)
    assert result.state is WriteState.CONFIRMED, result.detail
    assert [r.method for r in egress.requests] == ["POST"]


@pytest.mark.asyncio
async def test_listing_for_a_page_write_uses_its_own_tab() -> None:
    """The duplicate check never navigates the filled form away."""

    from hydra_aci.core.ports import StepResult
    from hydra_aci.core.schema import Verdict
    from hydra_aci.core.testing import FakeBrowserHost, ScriptedExecutor
    from hydra_aci.core.write import CapabilityReadBack

    store = MemoryStore()
    listing = make_capability(key=make_key(OperationVerb.LIST, "Order", "shop.example"), params=())
    await store.put_capability(listing)
    executor = ScriptedExecutor({listing.id: [StepResult(Verdict.PASSED, ()), StepResult(Verdict.PASSED, ())]})
    form = shop_page(CommitGate(clock=FakeClock()))
    context = ExecutionContext(task_id="t", node_id="n", step=0, asked_by=PERSON, attended=True, page=form)
    host = FakeBrowserHost()
    await CapabilityReadBack(store, executor, browser=host).listing(checkout(), {}, context)
    await CapabilityReadBack(store, executor).listing(checkout(), {}, context)
    used = [call[2].page for call in executor.calls]
    assert used[0] is host.pages[0] and host.pages[0].closed and used[1] is None
