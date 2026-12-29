"""Small rules the end-to-end runs depend on: composed arguments, stated limits, units, intent, dates."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from hydra_aci.core.decide.choose import rank_by_facts
from hydra_aci.core.decide.intent import goal_intent
from hydra_aci.core.execute.values import shape
from hydra_aci.core.plan.compiler import HydraPlanCompiler
from hydra_aci.core.plan.decide_bridge import read_goal
from hydra_aci.core.plan.grammar import plan_grammar
from hydra_aci.core.plan.shapes import repair_path
from hydra_aci.core.ports import Option
from hydra_aci.core.resolve.forms import Control
from hydra_aci.core.plan.render import site_labels
from hydra_aci.core.schema import (Answer, Caller, CauseKind, ElementDescriptor, FreshnessStatus, GuidedStep, HumanStep,
                                    LiteralValue, OperationVerb, OutputSchema, RunResult, RunStatus, SideEffect,
                                    SourcePolicy, Verb)
from hydra_aci.core.spine.spine import _as_of
from hydra_aci.core.spine.values import Result, Unbound, bind_args
from hydra_aci.core.spine.writes import over_limit
from hydra_aci.core.write.errors import WriteRefused
from hydra_aci.core.write.forms import _option
from hydra_aci.core.write.pagetool import PageToolSender
from hydra_aci.core.testing.factories import make_capability, make_key, make_param, make_timed

TODAY = date(2027, 1, 11)


def test_a_composed_argument_is_filled_from_results_or_never_sent() -> None:
    env = {"r1": Result(values={"reference": make_timed("reference", "SH-12", evidence="ev_a")})}
    args = {"body": LiteralValue(value="Flight {r1.reference}", policy=SourcePolicy.MODEL_CHOICE)}

    bound = bind_args(args, env=env, inputs={}, asked_by=Caller())

    assert bound["body"].value == "Flight SH-12" and bound["body"].evidence == "ev_a"
    with pytest.raises(Unbound):
        bind_args({"body": LiteralValue(value="Flight {r1.seat}", policy=SourcePolicy.MODEL_CHOICE)},
                  env=env, inputs={}, asked_by=Caller())


def test_text_with_braces_that_are_not_references_is_sent_as_written() -> None:
    args = {"body": LiteralValue(value='{"a": 1}', policy=SourcePolicy.MODEL_CHOICE)}

    assert bind_args(args, env={}, inputs={}, asked_by=Caller())["body"].value == '{"a": 1}'


def _prepared(amount: float) -> SimpleNamespace:
    return SimpleNamespace(bound=(make_timed("total", {"amount": amount, "currency": "CHF"}),))


def test_a_total_above_a_whole_price_limit_is_never_sent() -> None:
    goal = "Buy them for at most CHF 45 including standard delivery."

    assert over_limit(goal, read_goal(goal, TODAY), _prepared(44.0)) is None
    message, forbidding = over_limit(goal, read_goal(goal, TODAY), _prepared(53.9))  # type: ignore[misc]
    assert forbidding and "CHF 53.90" in message


def test_a_total_above_an_item_limit_is_shown_to_the_person() -> None:
    goal = "Order a kettle for no more than CHF 60."

    found = over_limit(goal, read_goal(goal, TODAY), _prepared(64.9))

    assert found is not None and not found[1]


def test_minor_units_are_converted_once_when_read() -> None:
    shaped = shape({"items": [{"price_cents": 15900, "stops": 0}]},
                   OutputSchema(schema_={"type": "object"}, source_paths=()), items_path="$.items")

    assert shaped.row_data() == [{"price_cents": 159.0, "stops": 0}]


def test_a_changed_number_to_update_is_an_identity_change() -> None:
    intent = goal_intent("My number changed to 079 555 01 99. Update it on Citylink.")

    assert SideEffect.IDENTITY in intent.requested


def _reserve() -> object:
    date_param = make_param("date", "string", policy=SourcePolicy.GOAL).evolve(ty={"type": "string", "format": "date"})
    return make_capability(key=make_key(OperationVerb.CREATE, "Table", SideEffect.FINANCIAL), params=(date_param,))


EVENTS = make_capability(key=make_key(entity="Event"), params=(make_param("city", required=False),),
                         output=OutputSchema(schema_={"type": "object", "properties": {
                             "date": {"type": "string", "format": "date"}}}))


def _check(goal: str) -> list[str]:
    reserve = _reserve()
    plan = f"r1 = call {EVENTS.name}()\nr2 = call {reserve.name}(date=r1.date)"  # type: ignore[attr-defined]
    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[EVENTS, reserve],  # type: ignore[list-item]
                                                     inputs=read_goal(goal, TODAY))
    return [f.code for f in checked.findings]


def test_the_goal_saying_the_same_date_lets_a_result_date_fill_the_goal_date() -> None:
    assert "source_policy" not in _check("Reserve a table at Nori on the same date as the cheapest concert.")
    assert "source_policy" in _check("Reserve a table at Nori for the cheapest concert.")


def test_sites_are_labelled_by_the_persons_names() -> None:
    goal = "Buy at Northwind Goods (http://127.0.0.3:1/) or at Daily Pantry (http://127.0.0.4:1/)."

    assert site_labels(goal, ["127.0.0.3:1", "127.0.0.4:1"]) == {"127.0.0.3:1": "northwind_goods",
                                                                "127.0.0.4:1": "daily_pantry"}


def test_the_page_tool_sender_still_asks_for_a_needed_sign_in() -> None:
    inner = SimpleNamespace(sign_in_needed=lambda capability: "https://library.test/")
    sender = PageToolSender(inner, clock=None, ids=None)  # type: ignore[arg-type]

    assert sender.sign_in_needed(make_capability()) == "https://library.test/"


def _rows(**fields: str) -> dict[str, object]:
    return {"type": "array", "items": {"type": "object", "properties": {k: {"type": v} for k, v in fields.items()}}}


@pytest.mark.parametrize(("properties", "written", "read"), [
    ({"slots": _rows(slot_id="string", time="string")}, ("items", 0, "slot_id"), ("slots", 0, "slot_id")),
    ({"slots": _rows(id="string", time="string")}, ("slots", 0, "slot_id"), ("slots", 0, "id")),
    ({"title": {"type": "string"}, "available": {"type": "integer"}}, ("books", 0, "available"), ("available",)),
    ({"results": _rows(price="number"), "date": {"type": "string"}}, ("flights", 0, "price"),
     ("results", 0, "price")),
])
def test_a_wrong_name_for_the_one_list_or_record_is_read_as_the_right_one(properties, written, read) -> None:
    assert repair_path({"type": "object", "properties": properties}, written) == read


SEARCH = make_capability(key=make_key(entity="Slot"), params=(), output=OutputSchema(schema_={
    "type": "object", "properties": {"slots": _rows(id="string", time="string")}}))
SHOP = make_capability(key=make_key(OperationVerb.CREATE, "Order", "shop.example", SideEffect.FINANCIAL), params=(
    make_param("amount", required=False, policy=SourcePolicy.GOAL),
    make_param("delivery", required=False, policy=SourcePolicy.MODEL_CHOICE)))
OVERVIEW = make_capability(key=make_key(OperationVerb.GET, "Overview", "shop.example"), params=(),
                           output=OutputSchema(schema_={"type": "object", "properties": {
                               "balance_due": {"type": "number"}}}))


def test_an_optional_argument_a_result_may_not_set_and_a_junk_value_are_left_out() -> None:
    goal = "Pay the outstanding balance on my account at the shop"
    plan = (f'r1 = call {OVERVIEW.name}()\nr2 = call {SHOP.name}(amount=r1.balance_due, delivery=")")\n'
            'done answer="{r2}"')

    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[OVERVIEW, SHOP], inputs=read_goal(goal, TODAY))

    assert checked.ok, checked.findings
    call = next(op for op in checked.program.ops if getattr(op, "cap", "") == SHOP.id)
    assert call.args == {}


def test_choosing_from_several_lists_is_offered_only_across_sites() -> None:
    elsewhere = make_capability(key=make_key(entity="Slot", site="other.example"), params=())
    one, two = (plan_grammar(caps).split("observe ::=")[1].splitlines()[0] for caps in ([SEARCH], [SEARCH, elsewhere]))

    assert '", " ref' not in one and '", " ref' in two


def test_the_words_of_an_option_pick_it_and_punctuation_picks_nothing() -> None:
    shipping = Control("shipping", "select", "std", options=[("std", "Standard, 3-5 days (CHF 4.90)"),
                                                             ("exp", "Express, next day (CHF 12.90)")],
                       label="Delivery")

    assert _option(shipping, "standard delivery") == "std"
    assert _option(shipping, "next day delivery") == "exp"
    for wanted in (")", "no express", "gift delivery"):
        with pytest.raises(WriteRefused):
            _option(shipping, wanted)


FLIGHTS = make_capability(key=make_key(entity="Flight"), params=(), output=OutputSchema(schema_={
    "type": "object", "properties": {"results": _rows(flight="string", price="number", depart="string")}}))


@pytest.mark.parametrize("program", [
    f'r1 = call {FLIGHTS.name}()\nr2 = observe r1 : list\ndone answer="{{r2.results[0].flight}}"',
    f'r1 = call {FLIGHTS.name}()',  # cut off before done: the added answer is chosen too
])
def test_the_cheapest_row_is_chosen_however_the_plan_reaches_the_list(program: str) -> None:
    goal = "Find the cheapest flight and give its number and departure time"

    checked = HydraPlanCompiler(today=TODAY).compile(program, shortlist=[FLIGHTS], inputs=read_goal(goal, TODAY))

    assert checked.ok, checked.findings
    observe, done = checked.program.ops[-2], checked.program.ops[-1]
    assert observe.question.expect == "row"
    assert f"{{{observe.bind}.flight}}" in done.answer.text and f"{{{observe.bind}.depart}}" in done.answer.text


def _event(ident: str, price: int, seats: int) -> Option:
    return Option(id=ident, label=ident, facts={"id": ident, "price": price, "seatsLeft": seats})


@pytest.mark.parametrize(("question", "chosen"), [
    ("Buy 2 tickets for the cheapest jazz evening in March 2027 that has seats", "b"),
    ("Buy 40 tickets for the cheapest jazz evening in March 2027 that has seats", "c"),
])
def test_the_cheapest_with_seats_skips_what_is_sold_out(question: str, chosen: str) -> None:
    offered = [_event("a", 22, 0), _event("b", 37, 15), _event("c", 58, 45)]

    assert rank_by_facts(question, offered) == chosen


def test_under_a_name_is_not_a_bound() -> None:
    tables = [Option(id=i, label=t, facts={"time": t}) for i, t in (("a", "18:30"), ("b", "19:00"), ("c", "19:30"))]

    assert rank_by_facts("Reserve a table at 19:00 under the name Nora Keller", tables) == "b"


def test_an_element_hash_that_reads_as_a_card_number_is_not_refused() -> None:
    """By chance a 64-bit fingerprint passes the card check; one did, and lost a whole site's commands."""

    target = ElementDescriptor(role="button", name="Search", fingerprint=4111111111111111110)
    capability = make_capability(steps=(GuidedStep(say="search", human=HumanStep(verb=Verb.CLICK, target=target)),))

    assert capability.steps[0].human.target.fingerprint == 4111111111111111110
    with pytest.raises(ValueError, match="card"):
        make_capability(description="pay with 4111 1111 1111 1111")


def test_a_stored_answer_handed_back_later_is_no_longer_fresh() -> None:
    """LRN-80, EVL-59: a resumed result says what its values are now, not when the run ended."""

    read = datetime(2027, 1, 11, 9, 0, tzinfo=timezone.utc)
    value = make_timed("price", 12, read_at=read).at_return(read)
    result = RunResult(status=RunStatus.VERIFIED, verified_as_of=read, answer=Answer(text="12", values=(value,)))

    later = _as_of(result, read + timedelta(days=2))

    assert value.status is FreshnessStatus.FRESH
    assert later.answer is not None and later.answer.values[0].status is FreshnessStatus.STALE
    assert later.status is RunStatus.PARTIAL and later.causes[-1].kind is CauseKind.STALE
