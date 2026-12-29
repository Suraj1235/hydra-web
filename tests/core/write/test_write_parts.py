"""The parts of a write: source rules, matching, limits, variants, page quoting, step and MCP sends."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from hydra_aci.core.ports import BoundArg, ExecutionContext, PreparedWrite, Snapshot
from hydra_aci.core.safety import CommitGate
from hydra_aci.core.schema import (PERSON, Caller, Constraint, Decision, DescriptorState, ElementDescriptor,
                                   GuidedStep, HumanStep, McpBinding, OperationVerb, PageState, PauseAnswer,
                                   PauseCard, PauseReason, PauseState, SideEffect, SourcePolicy, Verb)
from hydra_aci.core.testing import (FakeClock, FakePage, MemoryStore, SequentialIds, make_capability, make_key,
                                    make_param)
from hydra_aci.core.write import (ApprovalDesk, ApprovalError, AutoSender, Delivery, McpSender, PageQuoter, Quote,
                                  StepSender, UnsourcedValue, WriteRefused, check_sources, check_variants,
                                  extract_constraints, find_total, intent_id, violations)
from hydra_aci.core.write.card import bind_values, build_card
from hydra_aci.core.write.inverse import Undo
from hydra_aci.core.write.match import find, same_value
from hydra_aci.core.write.readback import Listing, Record, record_key
from hydra_aci.core.write.send import interpret
from hydra_aci.core.ports import FetchResponse

OUTSIDE = Caller(caller="openclaw", caller_id="caller_1", outside=True)


def pay(**params: Any) -> Any:
    specs = params or {"payee": SourcePolicy.GOAL, "amount": SourcePolicy.GOAL, "otp": SourcePolicy.PERSON_ASK}
    return make_capability(key=make_key(OperationVerb.CREATE, "Payment", "bank.example", SideEffect.FINANCIAL),
                           params=tuple(make_param(n, required=n != "otp", policy=p) for n, p in specs.items()))


@pytest.mark.parametrize("args, asked_by", [
    ({"payee": BoundArg("a@x.org", SourcePolicy.PAGE_OPTION, evidence="ev_1")}, PERSON),  # a page chose the payee
    ({"payee": BoundArg("a@x.org", SourcePolicy.MODEL_CHOICE)}, PERSON),
    ({"payee": BoundArg("a@x.org", SourcePolicy.GOAL)}, OUTSIDE),  # an outside agent's words are not yours
    ({"payee": BoundArg("a@x.org", SourcePolicy.CALLER)}, PERSON),
    ({"otp": BoundArg("123456", SourcePolicy.GOAL)}, PERSON),  # only the person gives a code
])
def test_a_value_from_the_wrong_source_is_refused(args: dict[str, BoundArg], asked_by: Caller) -> None:
    """§17.3.1 rule 2: writes never invent."""

    full = {"payee": BoundArg("a@x.org", SourcePolicy.GOAL), "amount": BoundArg("5", SourcePolicy.GOAL), **args}
    if asked_by.outside:
        full["amount"] = BoundArg("5", SourcePolicy.CALLER)
    with pytest.raises(UnsourcedValue):
        check_sources(pay(), full, asked_by)


def test_a_page_option_without_its_record_is_refused_and_a_caller_value_is_allowed_for_callers() -> None:
    seat = pay(seat=SourcePolicy.PAGE_OPTION)
    with pytest.raises(UnsourcedValue):
        check_sources(seat, {"seat": BoundArg("12C", SourcePolicy.PAGE_OPTION)}, PERSON)
    check_sources(seat, {"seat": BoundArg("12C", SourcePolicy.PAGE_OPTION, evidence="ev_1")}, PERSON)
    check_sources(seat, {"seat": BoundArg("12C", SourcePolicy.CALLER)}, OUTSIDE)


def test_a_row_the_model_chose_is_an_offered_option_only_with_its_record() -> None:
    """SAF-112: "model choice among offered options" is a source; a value the model wrote is not."""

    seat = pay(seat=SourcePolicy.PAGE_OPTION)
    check_sources(seat, {"seat": BoundArg("12C", SourcePolicy.MODEL_CHOICE, evidence="ev_1")}, PERSON)
    with pytest.raises(UnsourcedValue):
        check_sources(seat, {"seat": BoundArg("12C", SourcePolicy.MODEL_CHOICE)}, PERSON)


def test_the_intent_id_is_the_executors_so_both_see_one_ledger_entry() -> None:
    """§14.11.2: a retry, re-plan or resume finds the earlier send, whoever made it."""

    from hydra_aci.core.execute.base import Call, Commit

    capability = pay()
    args = {"payee": BoundArg("a@x.org", SourcePolicy.GOAL), "amount": BoundArg(5, SourcePolicy.GOAL),
            "card": BoundArg(None, SourcePolicy.PERSON_SAVED, handle="secret:card")}
    context = ExecutionContext(task_id="task_9", node_id="node_1", step=0, asked_by=PERSON, attended=True)
    call = Call(context=context, capability=capability, args=args, pages=None, validated=True, deadline=1.0)
    assert Commit(None, call).intent_id == intent_id("task_9", capability.id, args)  # type: ignore[arg-type]
    assert intent_id("task_8", capability.id, args) != intent_id("task_9", capability.id, args)


def _listing(*records: dict[str, Any]) -> Listing:
    return Listing(ok=True, records=tuple(Record(record_key(r), r) for r in records))


def test_read_back_compares_money_dates_and_text_as_the_site_means_them() -> None:
    assert same_value({"amount": 24.0, "currency": "CHF"}, "CHF 24.00")
    assert not same_value({"amount": 24.0, "currency": "CHF"}, "EUR 24.00")
    assert same_value("1,299.00", 1299)
    assert same_value("2027-03-05", "2027-03-05T10:00:00Z")
    assert same_value("bob@example.com", "Bob Meier <bob@example.com>")
    assert not same_value("bob@example.com", "bob@example.company")


def test_a_cancel_is_confirmed_only_by_the_record_gone_or_marked() -> None:
    before = frozenset({"SM-1"})
    live = find(OperationVerb.CANCEL, {}, before, _listing({"id": "SM-1", "status": "processing"}), target="SM-1")
    marked = find(OperationVerb.CANCEL, {}, before, _listing({"id": "SM-1", "status": "Cancelled"}), target="SM-1")
    gone = find(OperationVerb.CANCEL, {}, before, _listing(), target="SM-1")
    never = find(OperationVerb.CANCEL, {}, frozenset(), _listing(), target="SM-1")
    assert (live.kind, marked.kind, gone.kind, never.kind) == ("not_found", "found", "found", "ambiguous")


def test_an_update_is_confirmed_by_the_new_values_and_a_difference_is_named() -> None:
    before = frozenset({"a1"})
    ok = find(OperationVerb.UPDATE, {"street": "Seeweg 4"}, before, _listing({"id": "a1", "street": "seeweg 4"}),
              target="a1", target_name="address_id")
    off = find(OperationVerb.UPDATE, {"street": "Seeweg 4"}, before, _listing({"id": "a1", "street": "Seeweg 40"}),
               target="a1", target_name="address_id")
    assert ok.kind == "found" and off.kind == "mismatch" and "Seeweg 40" in off.detail


def test_commit_replies_that_leave_doubt_are_unknown_not_failed() -> None:
    """EXE-53: 5xx, 409 and errors in a 200 may have landed; only a clear 4xx is a refusal."""

    capability = pay()
    for status, body, expected in [(201, b'{"id": "p1"}', Delivery.ACCEPTED), (500, b"", Delivery.UNKNOWN),
                                   (409, b"", Delivery.UNKNOWN), (200, b'{"errors": [1]}', Delivery.UNKNOWN),
                                   (422, b"", Delivery.REJECTED), (403, b"<html>", Delivery.REJECTED)]:
        result = interpret(FetchResponse(status=status, url="https://bank.example/", body=body), capability)
        assert result.delivery is expected, status
    held = FetchResponse(status=429, url="https://bank.example/", headers={"x-hydra-not-sent": "cooldown"})
    assert interpret(held, capability).delivery is Delivery.NOT_SENT


def test_limits_come_from_the_goal_in_the_persons_words_and_stop_a_dearer_write() -> None:
    """§14.11.6."""

    limits = extract_constraints("book 2 tickets to Bern under CHF 80, not before 10", today=date(2027, 1, 12),
                                 ids=SequentialIds())
    fields = {(c.field, c.op) for c in limits}
    assert {("total", "at_most"), ("time", "after"), ("quantity", "equals")} <= fields
    assert any("under CHF 80" in c.text for c in limits)
    broken = violations(limits, {"total": {"amount": 95, "currency": "CHF"}, "quantity": 2, "time": "09:40"})
    assert len(broken) == 2
    assert violations(limits, {"total": {"amount": 70, "currency": "CHF"}, "time": "10:05"}) == ()
    other = [Constraint(id="l1", text="under 80 euros", kind="budget", field="total", op="at_most",
                        value={"amount": 80, "currency": "EUR"})]
    assert violations(other, {"total": {"amount": 70, "currency": "CHF"}})  # cannot be shown to hold


@pytest.mark.parametrize("goal, attributes, mismatch", [
    ("buy the blue mug", {"colour": "red"}, True),
    ("order the jacket in size M", {"size": "L"}, True),
    ("order the jacket in size M", {"size": "M"}, False),
    ("get the 256 GB phone", {"storage": "128 GB"}, True),
    ("fly economy to Oslo", {"class": "business"}, True),
    ("buy a mug, not the red one", {"colour": "blue"}, False),
])
def test_a_variant_unlike_the_goal_is_named(goal: str, attributes: dict[str, str], mismatch: bool) -> None:
    """SAF-115."""

    report = check_variants(goal, {}, Quote(attributes=attributes), today=date(2027, 1, 12))
    assert bool(report.mismatches) is mismatch, report


def test_a_variant_the_site_does_not_show_is_listed_as_unchecked() -> None:
    report = check_variants("order the jacket in size M", {}, Quote(), today=date(2027, 1, 12))
    assert not report.mismatches and "size m" in report.unchecked[0]


def test_the_total_is_the_total_line_never_the_subtotal() -> None:
    text = "Items\nSubtotal CHF 45.00\nShipping CHF 6.00\nTotal CHF 51.00\n"
    assert find_total(text) == (51.0, "CHF")
    assert find_total("Order total\n1.299,00 €") == (1299.0, "EUR")
    assert find_total("Subtotal CHF 45.00") is None


@pytest.mark.asyncio
async def test_a_page_quote_reads_total_and_ticked_extras_without_acting() -> None:
    """SAF-48: pre-ticked add-ons and consents are seen before the card."""

    def box(name: str, value: str) -> Any:
        from hydra_aci.core.ports import ElementCandidate

        return ElementCandidate(handle=name, descriptor=ElementDescriptor(role="checkbox", name=name), value=value)

    page = FakePage(Snapshot(url="https://shop.example/review", title="Summary", epoch=1, state=PageState.LOADED,
                             text="Total CHF 53.00", elements=(
                                 box("2-year protection plan (+CHF 29.00)", "true"),
                                 box("Send me weekly offers", "true"), box("Gift wrap", "false"))))
    context = ExecutionContext(task_id="t", node_id="n", step=0, asked_by=PERSON, attended=True, page=page)
    quote = await PageQuoter(clock=FakeClock(), ids=SequentialIds()).quote(pay(), {}, context)
    assert quote.value("total") == {"amount": 53.0, "currency": "CHF"}
    assert [line.kind for line in quote.basket.lines] == ["addon"] and quote.basket.lines[0].amount == 29.0
    assert quote.basket.consents == frozenset({"Send me weekly offers"})
    assert page.acts == []


def _page_write(steps: bool = True) -> Any:
    click = HumanStep(verb=Verb.CLICK, target=ElementDescriptor(role="button", name="Place order"))
    return make_capability(key=make_key(OperationVerb.CREATE, "Order", "shop.example", SideEffect.FINANCIAL),
                           params=(), binding=None, state=DescriptorState.CANDIDATE,
                           steps=(GuidedStep(say="place the order", human=click),) if steps else ())


@pytest.mark.asyncio
async def test_a_page_click_whose_request_is_unknown_is_not_made() -> None:
    """Default deny: without the request to bind, the gate could not hold a wrong one."""

    capability = _page_write()
    prepared = PreparedWrite(capability=capability, args={}, intent_id="intent_1", operation=capability.op_key,
                             card=PauseCard(reason=PauseReason.FINANCIAL, title="t", site="shop.example"))
    context = ExecutionContext(task_id="t", node_id="n", step=0, asked_by=PERSON, attended=True)
    with pytest.raises(WriteRefused, match="cannot tell"):
        await StepSender(clock=FakeClock(), ids=SequentialIds()).expected(prepared, context)


@pytest.mark.asyncio
async def test_an_mcp_commit_reports_refused_lost_and_error_honestly() -> None:
    class Result:
        def __init__(self, **kwargs: Any) -> None:
            self.is_error, self.structured, self.detail, self.refused, self.lost = False, None, "", False, False
            self.__dict__.update(kwargs)

    class Caller_:
        def __init__(self, *results: Result) -> None:
            self.results = list(results)

        async def call(self, *args: Any, **kwargs: Any) -> Result:
            assert kwargs["intent_id"] == "intent_1"
            return self.results.pop(0)

    capability = make_capability(key=make_key(OperationVerb.CREATE, "Note", "mcp.example", SideEffect.REVERSIBLE),
                                 params=(), binding=McpBinding(server="srv_1", tool="add_note"))
    prepared = PreparedWrite(capability=capability, args={}, intent_id="intent_1", operation=capability.op_key,
                             card=PauseCard(reason=PauseReason.UNVALIDATED_ACT, title="t", site="mcp.example"))
    context = ExecutionContext(task_id="t", node_id="n", step=0, asked_by=PERSON, attended=True)
    results = Caller_(Result(refused=True), Result(lost=True), Result(is_error=True),
                      Result(structured={"id": "n1"}))
    sender = McpSender(results, clock=FakeClock(), ids=SequentialIds())
    outcomes = [(await sender.send(prepared, context)) for _ in range(4)]
    assert [o.delivery for o in outcomes] == [Delivery.NOT_SENT, Delivery.UNKNOWN, Delivery.REJECTED,
                                              Delivery.ACCEPTED]
    assert outcomes[3].record_id == "n1"
    assert await sender.expected(prepared, context) is None
    with pytest.raises(WriteRefused):
        await AutoSender().send(prepared, context)


@pytest.mark.asyncio
async def test_answers_are_versioned_and_disagreeing_answers_commit_nothing() -> None:
    """EXE-92, EXE-93: the host orders answers by version; blind disagreement re-asks."""

    store, clock = MemoryStore(), FakeClock()
    desk = ApprovalDesk(store, clock=clock, ids=SequentialIds())
    capability = pay()
    card = PauseCard(reason=PauseReason.FINANCIAL, title="Pay", site="bank.example", operation=capability.op_key)
    record = await desk.ask(card, task_id="task_1")
    phone = PauseAnswer(decision=Decision.APPROVE, version_seen=1, device="phone", at=clock.now())
    laptop = PauseAnswer(decision=Decision.DECLINE, version_seen=1, device="laptop", at=clock.now())
    await desk.record(record.id, phone)
    updated = await desk.record(record.id, laptop)
    assert updated.resolve(clock.now()).state is PauseState.CONFLICT
    with pytest.raises(ApprovalError, match="disagree"):
        await desk.approval(record.id, operation=capability.op_key, intent_id="intent_1", bound=())
    clock.advance(3_600)
    with pytest.raises(ApprovalError, match="expired"):
        await desk.record(record.id, phone)


def test_the_commit_gate_port_is_the_safety_gate() -> None:
    assert CommitGate().check.__name__ == "check"


@pytest.mark.asyncio
@pytest.mark.parametrize(("effect", "fields", "named"), [
    (SideEffect.SEND, {"To": "dana@example.test", "Message": "Running late"}, "dana@example.test"),
    (SideEffect.FINANCIAL, {"Payee IBAN": "CH93 0076 2011 6238 5295 7"}, "CH93 0076 2011 6238 5295 7"),
    (SideEffect.FINANCIAL, {"Email": "nora@example.test"}, "shop.example"),  # the buyer's own: the shop is paid
    (SideEffect.SEND, {"Email": "nora@example.test", "Message": "Hello"}, None),  # nobody named: refused
], ids=["message", "transfer", "checkout", "unnamed message"])
async def test_a_page_button_card_names_who_receives_it(effect: SideEffect, fields: dict[str, str],
                                                        named: str | None) -> None:
    """SCH-100: the card names the recipient the page shows, or the step is refused."""

    from hydra_aci.core.ports import ElementCandidate

    elements = tuple(ElementCandidate(handle=name, descriptor=ElementDescriptor(role="textbox", name=name), value=value)
                     for name, value in fields.items())
    page = FakePage(Snapshot(url="https://shop.example/new", title="New", epoch=1, state=PageState.LOADED,
                             text="Total CHF 5.00", elements=elements))
    context = ExecutionContext(task_id="t", node_id="n", step=0, asked_by=PERSON, attended=True, page=page)
    press = GuidedStep(say="send", human=HumanStep(verb=Verb.CLICK, target=ElementDescriptor(role="button", name="Send")))
    click = make_capability(key=make_key(OperationVerb.SUBMIT, "Send", "shop.example", effect), params=(), binding=None,
                            state=DescriptorState.CANDIDATE, steps=(press,))
    quoter = PageQuoter(clock=FakeClock(), ids=SequentialIds())
    if named is None:
        with pytest.raises(WriteRefused, match="who would receive it"):
            await quoter.quote(click, {}, context)
        return
    quote = await quoter.quote(click, {}, context)

    card = build_card(click, {}, intent="intent_1", reason=PauseReason.SEND, asked_by=PERSON, quote=quote,
                      undo=Undo(None), warnings=(), bound=bind_values({}, quote, at=FakeClock().now(), evidence="ev_1"))

    assert ("recipient", named) in [(line.label, line.value) for line in card.lines]
