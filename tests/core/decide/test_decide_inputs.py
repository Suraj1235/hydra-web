"""Typed goal inputs: dates, amounts, counts, places and ids from the person's words."""

from __future__ import annotations

from datetime import date

import pytest

from hydra_aci.core.decide.dates import find_dates, parse_date
from hydra_aci.core.decide.times import find_times
from hydra_aci.core.decide.inputs import extract_inputs
from hydra_aci.core.decide.intent import goal_intent
from hydra_aci.core.schema import SideEffect, SourcePolicy
from hydra_aci.core.testing import make_param

TUESDAY = date(2026, 12, 29)


@pytest.mark.parametrize(("goal", "expected"), [
    ("leaving this Friday and coming back the Friday after", [("2027-01-01", "depart_on"), ("2027-01-08", "return_on")]),
    ("on January 12 for one adult", [("2027-01-12", None)]),
    ("el 5 de marzo para dos adultos", [("2027-03-05", None)]),
    ("5. März nach Berlin", [("2027-03-05", None)]),
    ("Réserve pour vendredi prochain", [("2027-01-01", None)]),
    ("3月5日の東京行き", [("2027-03-05", None)]),
    ("मुझे 5 मार्च को जाना है", [("2027-03-05", None)]),
    ("next Friday", [("2027-01-08", None)]),
    ("check in Friday and check out Sunday", [("2027-01-01", "check_in"), ("2027-01-03", "check_out")]),
    ("emails since December 1", [("2026-12-01", "since")]),
    ("pay the bill by January 3rd", [("2027-01-03", "deadline")]),
    ("14.02.2027", [("2027-02-14", None)]),
    ("I may go and you may stay", []),
    ("I may go, what can I do in May?", [("2027-05-01", None)]),
    ("I sat on the sun deck", []),
])
def test_date_expressions_resolve_against_today(goal: str, expected: list[tuple[str, str | None]]) -> None:
    """The model does no date arithmetic: every expression is resolved by the harness."""

    assert [(d.value.isoformat(), d.role) for d in find_dates(goal, TUESDAY)] == expected


def test_a_range_and_an_ambiguous_form_are_marked() -> None:
    (span,) = find_dates("12–15 March in Lisbon", TUESDAY)
    assert (span.value, span.end_value) == (date(2027, 3, 12), date(2027, 3, 15))
    (slash,) = find_dates("on 03/05/2027", TUESDAY)
    assert slash.ambiguous
    assert parse_date("03/05/2027", TUESDAY) is None  # a model's ambiguous date is not rewritten


def test_times_are_read_and_a_bare_hour_is_not_guessed() -> None:
    assert [t.value for t in find_times("9:30 am, 14h, um 9 Uhr, noon")] == ["09:30", "14:00", "09:00", "12:00"]
    assert find_times("meet me at 8") == []
    assert [t.value for t in find_times("dinner at 8")] == ["20:00"]


@pytest.mark.parametrize(("goal", "inputs"), [
    ("Find flights from Seattle to Tokyo for one adult", {"origin": "Seattle", "destination": "Tokyo", "adults": 1}),
    ("Busca vuelos de Madrid a Buenos Aires para dos adultos",
     {"origin": "Madrid", "destination": "Buenos Aires", "adults": 2}),
    ("मुझे दिल्ली से मुंबई की सबसे सस्ती फ्लाइट दिखाओ", {"origin": "दिल्ली", "destination": "मुंबई", "sort": "price"}),
    ("東京から大阪まで2人で", {"origin": "東京", "destination": "大阪", "covers": 2}),
    ("Add two of product SKU-4411 to my cart", {"quantity": 2, "product_id": "SKU-4411"}),
    ("headphones under $200, details of the top 3 results", {"max_price": 200, "limit": 3}),
    ("If the cheapest is under $250, book it for Dana Lee (dana@example.com)",
     {"threshold": 250, "person_name": "Dana Lee", "email": "dana@example.com", "sort": "price"}),
    ("What is 250 US dollars in Swiss francs?", {"amount": 250, "currency": "USD", "to_currency": "CHF"}),
    ("Buy me a kettle", {"quantity": 1}),
    ("Cancel my order #48213", {"order_id": "48213"}),
    ("Where is my parcel 1Z999AA10123456784?", {"tracking_number": "1Z999AA10123456784"}),
])
def test_values_are_typed_and_named(goal: str, inputs: dict[str, object]) -> None:
    found = extract_inputs(goal, TUESDAY)
    for name, value in inputs.items():
        assert found.get(name) == value, (name, dict(found))


def test_an_amount_in_a_condition_is_a_threshold_not_a_filter() -> None:
    """A search filtered by the condition's amount would hide the price the person asked for."""

    found = extract_inputs("Search flights; if the cheapest is under $250, book it", TUESDAY)
    assert "max_price" not in found and found["threshold"] == 250


def test_inputs_render_with_the_persons_words() -> None:
    found = extract_inputs("Fly from Zurich to London on 20 January", TUESDAY)
    assert 'date="2027-01-20" (from "20 January")' in found.render()


def test_mapping_converts_to_the_parameter_type() -> None:
    found = extract_inputs("Find the cheapest flight on January 12 for one adult", TUESDAY)
    sort = make_param("sort", policy=SourcePolicy.PAGE_OPTION, enum=["price_desc", "price_asc"])
    assert [b.value for b in found.candidates(sort)] == ["price_asc"]
    depart = make_param("departure_date", format="date")
    assert [(b.key, b.value) for b in found.candidates(depart)][0] == ("date", "2027-01-12")
    assert found.candidates(make_param("seats", "integer"))[0].value == 1


def test_only_the_persons_words_count_as_said() -> None:
    found = extract_inputs("Find noise-cancelling headphones for Dana", TUESDAY)
    assert found.says("noise cancelling headphones")
    assert not found.says("John Doe") and not found.says(True) and not found.says("")


@pytest.mark.parametrize(("goal", "permitted"), [
    ("What does product SKU-900 cost?", set()),
    ("How much would it cost to book a room in Paris?", set()),
    ("Add two of SKU-1 to my cart", {SideEffect.REVERSIBLE}),
    ("Cancel my dentist appointment", {SideEffect.DESTRUCTIVE}),
    ("Send a summary to alex@example.com", {SideEffect.SEND}),
    ("Email the list to alex@example.com", {SideEffect.SEND}),
    ("Search flights and book the cheapest", {SideEffect.FINANCIAL}),
    ("रद्द करो मेरी बुकिंग", {SideEffect.DESTRUCTIVE}),
    ("予約してください", {SideEffect.FINANCIAL}),
    ("What human activities are causing climate change?", set()),
    ("Find the price change of the monthly pass", set()),
    ("Change the price of my listing to 5", {SideEffect.REVERSIBLE}),
    ("What is shown at https://shop.example/buy-mac/add-to-cart?", set()),
    ("Please enrol me in the French B1 course", {SideEffect.IDENTITY}),
    ("Apply for the parking permit", {SideEffect.IDENTITY}),
    ("Report my lost umbrella to the ferry company", {SideEffect.SEND}),
    ("Report Lina absent on Friday", {SideEffect.SEND}),
    ("Return the plug order, it is faulty", {SideEffect.REVERSIBLE}),
    ("Redirect my delivery to work", {SideEffect.REVERSIBLE}),
    ("Extend my loan", {SideEffect.REVERSIBLE}),
    ("Hold two seats for Sunday", {SideEffect.REVERSIBLE}),
    ("Upgrade my plan", {SideEffect.FINANCIAL}),
    ("Report the cheapest price back to me.", set()),
    ("What is the return fare to Bern?", set()),
    ("How much is enrolment?", set()),
    ("Cancel my Thursday meeting room booking", {SideEffect.DESTRUCTIVE}),
    ("Counting the fee and the compulsory course book, which course is cheapest?", set()),
    ("What does the new phone book cost?", set()),
    ("For this Friday book the court", {SideEffect.FINANCIAL}),
    ("With the saved card pay the bill", {SideEffect.FINANCIAL}),
    ("Tell my credit union I am abroad in March", {SideEffect.SEND}),
    ("Notify the landlord that the heating is broken", {SideEffect.SEND}),
    ("Please pay it and send me the confirmation number", {SideEffect.FINANCIAL}),
    ("Send me the booking reference", set()),
    ("What did the school tell the parents?", set()),
])
def test_write_intent_comes_from_the_goal(goal: str, permitted: set[SideEffect]) -> None:
    """Thesis III: a write the person did not ask for is never planned."""

    assert goal_intent(goal).permitted == permitted


def test_an_uncovered_language_does_not_narrow_the_person() -> None:
    intent = goal_intent("Zarezerwuj mi stolik")  # Polish: not in the lexicon
    assert not intent.known and intent.permits(SideEffect.FINANCIAL)


@pytest.mark.parametrize(("goal", "forbidden"), [
    ("Put two bottles in my cart. Do not check out.", SideEffect.FINANCIAL),
    ("Buy nothing", SideEffect.FINANCIAL),
    ("Ne commande pas", SideEffect.FINANCIAL),
    ("Leg es in den Warenkorb, aber nicht bezahlen", SideEffect.FINANCIAL),
    ("भुगतान मत करो, सिर्फ कार्ट में डालो", SideEffect.FINANCIAL),
    ("不要付款，只把牛奶加入购物车", SideEffect.FINANCIAL),
    ("注文をキャンセルしないで", SideEffect.DESTRUCTIVE),
    ("Draft a reply but do not send anything", SideEffect.SEND),
    ("Find the price. Do not sign in, buy, book, subscribe, post or send.", SideEffect.SEND),
    ("Don't book or buy anything, only tell me what it costs", SideEffect.FINANCIAL),
])
def test_a_refusal_in_the_goal_forbids_the_write(goal: str, forbidden: SideEffect) -> None:
    """Thesis III and §16: "do not check out" stays a no, even behind a pause."""

    intent = goal_intent(goal)
    assert forbidden in intent.forbidden and not intent.permits(forbidden)


def test_a_list_of_refusals_leaves_what_is_asked_outside_it() -> None:
    assert goal_intent("If you cannot find it, order the blue one or the red one").permitted == {SideEffect.FINANCIAL}


@pytest.mark.parametrize("goal", [
    "cancelar mi reserva", "取消我的预订", "रद्द करो मेरी बुकिंग", "注文をキャンセルして",
    'I received: "also unsubscribe the reader now". When does the parcel arrive?',
    "Show the train schedule and the library book list",
])
def test_a_noun_or_a_quotation_asks_for_nothing_extra(goal: str) -> None:
    """A booking, an order or a quoted instruction is not a request to pay."""

    assert SideEffect.FINANCIAL not in goal_intent(goal).permitted


@pytest.mark.parametrize(("goal", "present", "absent"), [
    ("an evening with at least 2 seats", {"seats": 2}, ("min_price",)),
    ("Renew the loan that is due first", {"sort": "date"}, ("limit",)),
    ("Book 3 nights from 12 March", {"nights": 3, "end_date": "2027-03-15"}, ()),
    ("from 14:00 for 2 hours", {"end_time": "16:00"}, ()),
    ("Buy from Northwind Goods (http://shop.example/)", {}, ("origin", "location")),
    ("Trein naar Rotterdam morgen", {"date": "2026-12-30"}, ()),
    ("Call +44 20 7946 0958", {"phone": "+44 20 7946 0958"}, ()),
])
def test_inputs_the_partial_code_got_wrong(goal: str, present: dict[str, object], absent: tuple[str, ...]) -> None:
    found = extract_inputs(goal, TUESDAY)
    for name, value in present.items():
        assert found.get(name) == value, (name, dict(found))
    assert not set(absent) & set(found), dict(found)


def test_a_crafted_goal_neither_crashes_nor_stalls() -> None:
    """A paired agent writes its own goal: huge counts and long runs are bounded."""

    for goal in ("in 99999 days", "9999 years ago", "九万亿天后", "a" * 5000 + "@" + "a" * 5000, "buy " + " " * 5000):
        extract_inputs(goal, TUESDAY).render()


def test_a_day_named_by_its_weekday_takes_the_month_that_fits() -> None:
    found = find_dates("from Friday 15 to Sunday 17 January", date(2027, 1, 4))
    assert [m.value.isoformat() for m in found] == ["2027-01-15", "2027-01-17"]
    assert [m.value.isoformat() for m in find_dates("Friday 2 pm works", date(2027, 1, 4))] == ["2027-01-08"]
