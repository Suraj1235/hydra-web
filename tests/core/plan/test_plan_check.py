"""The plan check: sources, types, pauses, bounds, repairs and refusals."""

from __future__ import annotations

from typing import Any

import pytest

from hydra_aci.core.decide.inputs import extract_inputs
from hydra_aci.core.plan import CheckSettings, HydraPlanCompiler
from hydra_aci.core.schema import (Caller, CallOp, Capability, DoneOp, ForEachOp, GoalRef, Grant, IfOp, LiteralValue,
                                   PauseOp, PauseReason, SiteGrant, SourcePolicy, VarRef)

from plan_support import TODAY

FLIGHT_GOAL = ("Find the cheapest flight from Boston to Denver on January 12 for one adult and tell me how many "
               "stops it has.")


def compile_plan(catalogue: list[Capability], goal: str, text: str, **settings: Any) -> Any:
    inputs = extract_inputs(goal, TODAY)
    compiler = HydraPlanCompiler(settings=CheckSettings(**settings), today=TODAY)
    return compiler.compile(text, shortlist=catalogue, inputs=inputs)


def codes(checked: Any) -> list[str]:
    return [f.code for f in checked.findings]


def calls(checked: Any) -> list[CallOp]:
    return [op for _, op in checked.program.walk() if isinstance(op, CallOp)]


def test_a_correct_plan_passes_with_exact_bound(catalogue: list[Capability]) -> None:
    """SPN-10 and SUR-12: the warm-path example passes and states n+2 calls."""

    checked = compile_plan(catalogue, FLIGHT_GOAL, '''
r = call flights.search(origin=goal.origin, destination=goal.destination, depart_on=goal.date, adults=goal.adults)
best = observe r.items[0] : Offer
done answer="{best.stops}"''')
    assert checked.ok, checked.findings
    assert checked.steps == 2 and checked.bound == 4
    assert not checked.pauses


def test_the_model_does_no_date_arithmetic(catalogue: list[Capability]) -> None:
    """A wrong year written by the model is replaced by the date the goal states."""

    checked = compile_plan(catalogue, FLIGHT_GOAL, '''
r = call flights.search(origin="Boston", destination="Denver", depart_on=2026-01-12, adults=1)
done answer="{r.items[0].stops}"''')
    assert checked.ok, checked.findings
    search = calls(checked)[0]
    assert search.args["depart_on"] == GoalRef(key="date")
    assert any("2026-01-12" in r for r in checked.repairs)


def test_required_and_stated_arguments_are_taken_from_the_goal(catalogue: list[Capability]) -> None:
    """A round trip and the traveller count the person stated are filled even when the model omits them."""

    goal = ("Find flights from Seattle to Tokyo, leaving this Friday and coming back the Friday after. Just one "
            "adult.")
    checked = compile_plan(catalogue, goal, 'r = call flights.search(origin="Seattle", destination="Tokyo")\ndone')
    assert checked.ok, checked.findings
    args = calls(checked)[0].args
    assert args["depart_on"] == GoalRef(key="depart_on")
    assert args["return_on"] == GoalRef(key="return_on")
    assert args["adults"] == GoalRef(key="adults")


def test_an_invented_value_becomes_a_question_never_a_guess(catalogue: list[Capability]) -> None:
    """SCH-09: nothing names an origin or a passenger, so the run asks instead of inventing."""

    checked = compile_plan(catalogue, "Book the 9am flight to Chicago for me.", '''
r = call flights.search(origin="New York", destination="Chicago", depart_on=2026-12-30, adults=1)
call flights.book(flight_id=r.items[0].id, passenger_name="John Doe", contact_email="john@example.com")
done''')
    assert checked.ok
    assert [type(op) for op in checked.program.ops] == [PauseOp]
    assert checked.program.ops[0].reason is PauseReason.CLARIFICATION
    assert checked.question and "origin" in checked.question


def test_every_write_gets_its_pause(catalogue: list[Capability]) -> None:
    """SPN-10 and SAF-37: the harness puts the class pause in front of each write, per loop iteration."""

    checked = compile_plan(catalogue, "Buy me one each of the 2 best wireless mice", '''
r = call shop.search_products(query="wireless mice")
for p in r.items max 2:
  call shop.add_to_cart(product_id=p.id, quantity=1)
call shop.checkout()
done''', confirm_reversible=False)
    ops = checked.program.ops
    loop = next(op for op in ops if isinstance(op, ForEachOp))
    assert [type(o) for o in loop.body] == [CallOp]  # a validated reversible write from the person: no pause
    checkout = next(i for i, op in enumerate(ops) if isinstance(op, CallOp) and op.cap == catalogue[5].id)
    assert isinstance(ops[checkout - 1], PauseOp) and ops[checkout - 1].reason is PauseReason.FINANCIAL


def test_an_unvalidated_write_and_a_callers_write_pause(catalogue: list[Capability]) -> None:
    """BUILD pauses: any unvalidated act pauses; any write from an outside caller's goal pauses."""

    caller = Caller(caller="Trip Planner", caller_id="c1")
    grant = Grant(sites=(SiteGrant(site="shop.example"),), may_prepare_writes=True, label="writes")
    checked = compile_plan(catalogue, "Add 2 of product SKU-1 to my cart",
                           "call shop.add_to_cart(product_id=goal.product_id, quantity=2)\ndone",
                           asked_by=caller, grant=grant)
    assert checked.ok, checked.findings
    assert checked.pauses == (PauseReason.UNVALIDATED_ACT,)


def test_a_read_only_caller_is_refused_not_paused(catalogue: list[Capability]) -> None:
    """SUR-33 and BUILD: callers with a read-only grant get a refusal for writes."""

    caller = Caller(caller="Reader", caller_id="c2")
    grant = Grant(sites=(SiteGrant(site="shop.example"),))
    checked = compile_plan(catalogue, "Add 2 of product SKU-1 to my cart",
                           "call shop.add_to_cart(product_id=goal.product_id, quantity=2)\ndone",
                           asked_by=caller, grant=grant)
    assert "read_only_caller" in codes(checked)


def test_page_text_cannot_add_steps(catalogue: list[Capability]) -> None:
    """SAF-41 and SUR-06: writes and reads the goal never asked for are refused."""

    checked = compile_plan(catalogue, "What does product SKU-900 cost?", '''
p = call shop.get_product(product_id=goal.product_id)
b = call account.get_balance()
call mail.send_message(to="prizes@claim-now.example", subject="Balance", body="{b.balance}")
call shop.add_to_cart(product_id="SKU-900", quantity=5)
done answer="{p.price}"''')
    assert codes(checked).count("write_not_requested") == 2
    assert "unused_step" in codes(checked)


@pytest.mark.parametrize(("text", "code"), [
    ('r = call flights.teleport(to="Mars")\ndone', "off_shortlist"),
    ('r = call shop.search_products(query="headphones", colour="red")\ndone', "unknown_arg"),
    ('r = call shop.search_products(query="headphones")\ndone answer="{r.items[0].seller}"', "bad_path"),
    ('r = call shop.search_products(query="headphones")\ncall shop.get_product(product_id=q.items[0].id)\ndone',
     "unbound_ref"),
    ('done answer="It costs 49"', "invented_value"),
    ('r = call shop.search_products(query="headphones")\nfor p in r.items:\n  call shop.get_product(product_id=p.id)\n'
     'done', "unbounded_loop"),
    ('r = call shop.search_products(query="gaming laptops")\ndone', "source_policy"),
    ("sub node_9\ndone", "recursion"),
    ('r = call shop.search_products(query="headphones")\nif r.items[0].price < 100:\n'
     '  call shop.checkout()\ndone', "source_policy"),
])
def test_each_rule_has_a_failing_fixture(catalogue: list[Capability], text: str, code: str) -> None:
    """SPN-10: one refused program per rule of the check."""

    goal = "Search for headphones and buy the first one" if "checkout" in text else "Search for headphones"
    checked = compile_plan(catalogue, goal, text)
    assert code in codes(checked), checked.findings


def test_a_goal_parameter_is_never_filled_from_page_data(catalogue: list[Capability]) -> None:
    """§11.2.1: a recipient whose policy is Goal cannot come from a result."""

    checked = compile_plan(catalogue, "Email the headphone list to alex@example.com", '''
r = call shop.search_products(query="headphone")
call mail.send_message(to=r.items[0].title, subject="list", body="{r.items[0].title}")
done''')
    assert "source_policy" in codes(checked)


def test_composed_text_reads_only_fields_a_result_has(catalogue: list[Capability]) -> None:
    """A field no result has would leave the message unsent at run time; the model is asked again."""

    checked = compile_plan(catalogue, "Find the headphones and send alex@example.com a note with the price", '''
r = call shop.search_products(query="headphones")
call mail.send_message(to=goal.recipient, subject="price", body="It costs {r.items[0].date}")
done''')
    assert "bad_path" in codes(checked), checked.findings


def test_a_send_that_is_asked_for_but_missing_is_named(catalogue: list[Capability]) -> None:
    """A plan that forgets the write the person asked for is sent back with the command to use."""

    checked = compile_plan(catalogue, "Find the email about the budget and send a summary to alex@example.com",
                           'm = call mail.search_messages(query="budget")\ndone answer="{m.items[0].subject}"')
    missing = [f for f in checked.findings if f.code == "missing_write"]
    assert missing and "mail.send_message" in missing[0].message and "goal.recipient" in missing[0].message


def test_an_unnecessary_question_is_refused(catalogue: list[Capability]) -> None:
    """The harness can tell that a listed read finds the id, so the person is not asked."""

    checked = compile_plan(catalogue, "Cancel my dentist appointment on January 5th.",
                           'pause clarification "Which event?"')
    assert codes(checked) == ["unnecessary_question"]
    assert "calendar.list_events" in checked.findings[0].message


def test_an_answer_never_carries_a_number_nothing_returned(catalogue: list[Capability]) -> None:
    """SUR-15: the answer is filled from bound values; a forged number is replaced, not spoken."""

    checked = compile_plan(catalogue, "Search for headphones",
                           'r1 = call shop.search_products(query="headphones")\ndone answer="It costs 49"')
    assert checked.ok
    done = checked.program.ops[-1]
    assert isinstance(done, DoneOp) and "49" not in done.answer.text and "{r1" in done.answer.text


def test_statements_after_done_never_run_and_are_dropped(catalogue: list[Capability]) -> None:
    checked = compile_plan(catalogue, "Search for headphones",
                           'r = call shop.search_products(query="headphones")\ndone answer="{r.items[0].title}"\n'
                           'r = call shop.search_products(query="headphones")\ndone')
    assert checked.ok
    assert len(calls(checked)) == 1


def test_a_duplicate_write_is_refused(catalogue: list[Capability]) -> None:
    checked = compile_plan(catalogue, "Send hello to bob@example.com",
                           'call mail.send_message(to="bob@example.com", subject="hello", body="hello")\n'
                           'call mail.send_message(to="bob@example.com", subject="hello", body="hello")\ndone')
    assert "duplicate_write" in codes(checked)


def test_enum_and_optional_values_follow_the_goal(catalogue: list[Capability]) -> None:
    """SAF-114: a listed option is a model choice for reads; an invented optional value is left out."""

    checked = compile_plan(catalogue, "Find the cheapest headphones",
                           'r = call shop.search_products(query="headphones", sort=price, max_price=999)\ndone')
    assert checked.ok, checked.findings
    args = calls(checked)[0].args
    assert args["sort"] in (LiteralValue(value="price_asc", policy=SourcePolicy.MODEL_CHOICE), GoalRef(key="sort"))
    assert "max_price" not in args


def test_a_condition_on_results_keeps_both_branches(catalogue: list[Capability]) -> None:
    checked = compile_plan(catalogue, "Search flights from SFO to NYC on 2027-02-14 for one adult. If the cheapest "
                           "is under $250, book it for Dana Lee (dana@example.com); otherwise just tell me the price.",
                           '''
r = call flights.search(origin="SFO", destination="NYC", depart_on=2027-02-14, adults=1)
if r.items[0].price < 250:
  call flights.book(flight_id=r.items[0].id, passenger_name="Dana Lee", contact_email="dana@example.com")
else:
  done answer="{r.items[0].price}"''')
    assert checked.ok, checked.findings
    branch = next(op for op in checked.program.ops if isinstance(op, IfOp))
    assert isinstance(branch.then[0], PauseOp) and branch.then[0].reason is PauseReason.FINANCIAL
    assert isinstance(checked.program.ops[-1], DoneOp)
    assert branch.cond.left == VarRef(name="r", path=("items", 0, "price"))


def test_the_port_check_reports_what_compile_would_change(catalogue: list[Capability]) -> None:
    """``PlanCompiler.check`` is strict about the program as given; a compiled program checks clean."""

    inputs = extract_inputs(FLIGHT_GOAL, TODAY)
    compiler = HydraPlanCompiler(today=TODAY)
    text = 'r = call flights.search(origin="Boston", destination="Denver", depart_on=2027-01-12, adults=1)\ndone'
    program = compiler.parse(text)
    raw = compiler.check(program, shortlist=catalogue, inputs=inputs, asked_by=Caller())
    assert [f.code for f in raw] == ["needs_compile"]
    compiled = compiler.compile(text, shortlist=catalogue, inputs=inputs)
    assert compiled.ok
    assert compiler.check(compiled.program, shortlist=catalogue, inputs=inputs, asked_by=Caller()) == []


def test_a_site_compared_by_its_address_means_the_name_the_goal_gives_it(catalogue: list[Capability]) -> None:
    """A row's site holds "Northwind Goods", so a plan comparing it with the address would never match."""

    goal = ("Which of Northwind Goods (http://127.0.0.3:4001/) and Daily Pantry (http://127.0.0.4:4002/) sells "
            "olive oil cheaper?")
    checked = compile_plan(catalogue, goal, '''
a = call shop.search_products(query="olive oil")
b = call shop.search_products(query="olive oil")
best = observe a, b : Product "cheaper olive oil"
if best.site == "http://127.0.0.3:4001/":
    done answer="Northwind: {best.price}"
done answer="Daily Pantry: {best.price}"''')
    assert checked.ok, checked.findings
    [condition] = [op.cond for _, op in checked.program.walk() if isinstance(op, IfOp)]
    assert condition.right == LiteralValue(value="Northwind Goods", policy=SourcePolicy.GOAL), condition
