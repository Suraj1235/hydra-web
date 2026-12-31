"""A run is ``done`` only when every asked action, answer field and topic is there."""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

from hydra_aci.core.completion import mismatched, unfilled, unmet_actions
from hydra_aci.core.decide.intent import goal_intent
from hydra_aci.core.decide.inputs import extract_inputs
from hydra_aci.core.execute.htmlread import _keep
from hydra_aci.core.plan import HydraPlanCompiler
from hydra_aci.core.schema import (FreshnessClass, ObserveOp, OperationVerb, SideEffect, SourcePolicy,
                                   TimedValue)
from hydra_aci.core.spine.choice import column_for, none_named, one_day, stated_rows
from hydra_aci.core.spine.program import _LISTY
from hydra_aci.core.spine.values import Result, _unreffed, lookup

sys.path.insert(0, str(Path(__file__).parent / "plan"))
from plan_support import NUM, STR, _items, command  # noqa: E402


class Write:
    def __init__(self, name: str, effect: SideEffect, *params: str) -> None:
        self.name, self.side_effect = name, effect
        self.op_key = type("Op", (), {"entity": name.split("_")[-1]})()
        self.params = tuple(type("Param", (), {"name": p})() for p in params)


def test_a_read_alone_never_does_the_asked_action() -> None:
    assert unmet_actions("Book the 07:30 spin class on Thursday.", []) == [
        "the goal asks to book, but no such action was confirmed"]


def test_every_asked_action_needs_its_own_write() -> None:
    goal = ("Change my phone number on Citylink, renew all my library loans, then write a note with the dates.")
    phone = Write("update_profile", SideEffect.IDENTITY, "phone")
    renew = Write("renew_loan", SideEffect.REVERSIBLE, "loan_id")
    note = Write("create_doc", SideEffect.REVERSIBLE, "title", "body")
    missing = unmet_actions(goal, [phone, phone, renew])
    assert len(missing) == 1 and "write" in missing[0]
    assert unmet_actions(goal, [phone, phone, renew, note]) == []


def test_one_press_that_names_two_asked_acts_does_both() -> None:
    goal = "Reserve the trailer (pay the deposit) and buy one adult ticket for the boat."
    reserve = Write("pay_deposit_and_reserve", SideEffect.FINANCIAL, "day")
    ticket = Write("pay_with_visa", SideEffect.FINANCIAL, "sailing")
    assert unmet_actions(goal, [reserve, ticket]) == []
    assert unmet_actions(goal, [reserve]) == ["the goal asks to buy, but no such action was confirmed"]
    assert unmet_actions("Book a room and pay the deposit.", [Write("book_room", SideEffect.FINANCIAL)])


def test_a_write_of_another_verb_is_not_the_asked_act() -> None:
    reserve = Write("update_reserve", SideEffect.REVERSIBLE, "id", "email")
    assert unmet_actions("Please enrol me in the French B1 course.", [reserve])
    assert unmet_actions("Rent the lamp for three months.", [Write("add_to_basket", SideEffect.REVERSIBLE, "id")])
    for goal, write in (("Enrol me in the course.", "submit_form"), ("Rent the lamp.", "place_order"),
                        ("Report my lost umbrella.", "submit_report"), ("Cancel my room booking.", "delete_booking")):
        assert not unmet_actions(goal, [Write(write, SideEffect.REVERSIBLE if "delete" not in write
                                              else SideEffect.DESTRUCTIVE)]), goal


def test_a_cart_add_is_not_the_purchase() -> None:
    assert unmet_actions("Buy one mug.", [Write("add_to_cart", SideEffect.REVERSIBLE, "id")])
    assert not unmet_actions("Buy one mug and pay with my saved card.", [Write("place_order", SideEffect.FINANCIAL)])


def test_a_changed_detail_is_one_act() -> None:
    assert [a.kind for a in goal_intent("My number changed to 079 555 01 99; update it.").actions] == ["details"]


def test_asked_fields_must_be_filled() -> None:
    value = TimedValue(name="r1.text", value="Nora: send the minutes", class_=FreshnessClass.RARE_RECORD,
                       read_at="2027-01-01T00:00:00Z", evidence="ev_1")
    fields = (("items", "array"), ("ticket", "string"), ("action_needed", "boolean"))
    assert unfilled(fields, [value], "") == [f"the answer has no {name}" for name, _ in fields]


@pytest.mark.parametrize(("goal", "answer", "ok"), [
    ("How many copies are in stock?", "yes", False),
    ("How many copies are in stock?", 20, True),
    ("Who wrote the first quote?", "(about)", False),
    ("What is the UPC of this book?", "index.html", False),
    ("Which file does the page link to?", "index.html", True),
])
def test_link_text_file_names_and_yes_no_do_not_answer(goal: str, answer: object, ok: bool) -> None:
    value = TimedValue(name="r1.value", value=answer, class_=FreshnessClass.RARE_RECORD,
                       read_at="2027-01-01T00:00:00Z", evidence="ev_1")
    assert (not mismatched(goal, [value])) is ok


def _row(**values: object) -> dict[str, TimedValue]:
    return {k: TimedValue(name=k, value=v, class_=FreshnessClass.RARE_RECORD, read_at="2027-01-01T00:00:00Z",
                          evidence="ev_1") for k, v in values.items()}


def test_code_picks_the_row_the_goal_states() -> None:
    slots = [_row(time="18:00", id="a"), _row(time="20:00", id="b")]
    assert stated_rows("Reserve a table at 20:00", slots) == [1]
    ciders = [_row(name="Orchard Apple Cider 750 ml", id="apple"), _row(name="Perry Pear Cider 750 ml", id="pear")]
    assert stated_rows("Buy two bottles of Orchard Apple Cider", ciders) == [0]
    events = [_row(title="Jazz A", seatsLeft=0), _row(title="Jazz B", seatsLeft=4)]
    assert stated_rows("Buy tickets for an evening with seats", events) == [1]
    assert stated_rows("Buy something nice", ciders) is None


def test_a_display_name_becomes_the_rows_id_or_option() -> None:
    rooms = [_row(name="Alpine", id="alpine"), _row(name="Lakeside", id="lakeside")]
    assert column_for("Alpine", "room_id", (), rooms) == "alpine"
    offers = [_row(name="Starter Box", offer="starter")]
    assert column_for("Starter Box", "offer", ("premium", "starter"), offers) == "starter"


def test_element_refs_do_not_make_a_new_page() -> None:
    assert _unreffed("Cart [e1] empty") == _unreffed("Cart [e42] empty")


def test_a_sum_written_into_the_answer_is_computed_over_every_list() -> None:
    catalogue = [command("bank.list_bills", OperationVerb.SEARCH, "bill", [], _items(amount=NUM)),
                 command("tel.list_top_ups", OperationVerb.SEARCH, "top_up", [], _items(price=NUM))]
    goal = "Add all 2026 bills and all 2026 top-ups."
    checked = HydraPlanCompiler().compile(
        "r1 = call bank.list_bills()\nr2 = call tel.list_top_ups()\n"
        'done answer="total_chf={r1.items[0].amount + r2.items[0].price}"',
        shortlist=catalogue, inputs=extract_inputs(goal, date(2027, 1, 1)))
    observe = next(op for _, op in checked.program.walk() if isinstance(op, ObserveOp))
    assert [r.path for r in (observe.question.of, *observe.question.also)] == [("items",), ("items",)]
    assert checked.ok, checked.findings


def test_no_row_is_taken_when_the_goal_names_none_of_them() -> None:
    ciders = [_row(name="Orchard Apple Cider"), _row(name="Perry Pear Cider")]
    assert none_named("Put two Tonic Water Samplers in my cart", ciders)
    assert not none_named("Rent the cheapest one", ciders)
    assert not none_named("Buy an apple drink", ciders)


def test_an_observe_named_like_a_command_still_picks_one_row() -> None:
    assert not _LISTY.match("list_products") and _LISTY.match("list[Offer]") and _LISTY.match("list")


def test_a_record_already_chosen_is_its_own_first_item() -> None:
    record = Result(values=_row(id="lakeside"))
    assert lookup(record, ("items", 0, "id")).value == "lakeside"


def test_a_display_name_is_not_an_id_and_a_same_day_date_is_not_guessed() -> None:
    rooms = command("rooms.search_rooms", OperationVerb.SEARCH, "room", [], _items(id=NUM))
    check = command("rooms.check_room", OperationVerb.GET, "room",
                    [("room_id", "string", True, SourcePolicy.PAGE_OPTION, {}),
                     ("date", "string", True, SourcePolicy.GOAL, {"format": "date"})], _items(hour=NUM))
    goal = "Is the Alpine room free on the same day as the concert?"
    checked = HydraPlanCompiler().compile('r = call rooms.check_room(room_id="Alpine", date="2027-03-04")\ndone',
                                          shortlist=[rooms, check], inputs=extract_inputs(goal, date(2027, 1, 1)))
    assert {"wrong_id", "invented_value"} <= {f.code for f in checked.findings}


def test_the_goals_date_picks_the_class_of_that_day() -> None:
    week = [_row(start="2027-01-12T07:30", id="a"), _row(start="2027-01-14T07:30", id="b")]
    assert stated_rows("Book the 07:30 spin class on Thursday 14 January", week, ["2027-01-14"]) == [1]


def test_a_year_filter_keeps_a_row_that_shows_no_date() -> None:
    rows = [{"date": "2026-01-05", "price": 1}, {"price": 2}, {"date": "2025-12-01", "price": 4}]
    assert _keep(rows, {"name_contains": "2026"}, {"entity": "top_up"}) == [0, 1]


def test_a_month_or_a_range_names_no_single_day() -> None:
    assert one_day({"date": "2027-01-14"}) == ["2027-01-14"]
    assert one_day({"start_date": "2027-02-01", "end_date": "2027-02-28"}) == []


def test_an_id_from_another_sites_list_is_refused() -> None:
    flights = command("air.search_flights", OperationVerb.SEARCH, "flight", [], _items(id=STR))
    cars = command("cars.search_cars", OperationVerb.SEARCH, "car", [], _items(id=STR))
    rent = command("cars.rent_car", OperationVerb.CREATE, "car",
                   [("id", "string", True, SourcePolicy.PAGE_OPTION, {})], {"type": "object"},
                   effect=SideEffect.FINANCIAL)
    checked = HydraPlanCompiler().compile(
        "r1 = call air.search_flights()\nr2 = call cars.search_cars()\ncall cars.rent_car(id=r1.items[0].id)\ndone",
        shortlist=[flights, cars, rent], inputs=extract_inputs("Rent a car.", date(2027, 1, 1)))
    assert "wrong_id" in {f.code for f in checked.findings}
