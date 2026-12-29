"""An answer of the first row: the whole list when all are asked, a chosen row for an extreme."""

from __future__ import annotations

from datetime import date

from hydra_aci.core.plan.compiler import HydraPlanCompiler
from hydra_aci.core.plan.decide_bridge import read_goal
from hydra_aci.core.schema import DoneOp, ObserveOp, OperationVerb, OutputSchema, SourcePolicy
from hydra_aci.core.testing.factories import make_capability, make_key, make_param

TODAY = date(2027, 1, 11)
EVENTS = make_capability(key=make_key(entity="Event"), params=(make_param("city", required=False),),
                         output=OutputSchema(schema_={"type": "array", "items": {"type": "object", "properties": {
                             "title": {"type": "string"}, "price": {"type": "number"}}}}))


def compile_for(goal: str):  # type: ignore[no-untyped-def]
    plan = f'r1 = call {EVENTS.name}(city="Zurich")\ndone answer="{{r1[0].title}}, {{r1[0].price}}"'
    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[EVENTS], inputs=read_goal(goal, TODAY))
    assert checked.ok, checked.findings
    assert checked.program is not None
    ops = checked.program.ops
    done = ops[-1]
    assert isinstance(done, DoneOp)
    return ops, done.answer.text


def test_asking_for_every_item_answers_with_the_whole_list() -> None:
    ops, text = compile_for("List every event in Zurich with title and price.")

    assert text == "{r1}"
    assert not any(isinstance(op, ObserveOp) for op in ops)


def test_an_extreme_adds_a_choice_over_the_rows() -> None:
    ops, text = compile_for("What is the cheapest event in Zurich? Give the title and price.")

    observe = ops[-2]
    assert isinstance(observe, ObserveOp) and observe.question.of is not None and observe.question.of.name == "r1"
    assert text == "{" + observe.bind + ".title}, {" + observe.bind + ".price}"


def test_asking_for_one_thing_keeps_the_first_row() -> None:
    _, text = compile_for("What is the title and price of the event in Zurich?")

    assert text == "{r1[0].title}, {r1[0].price}"


PAGE = make_capability(key=make_key(entity="Document"), params=(make_param("page", required=False),),
                       output=OutputSchema(schema_={"type": "string"}))


def test_a_whole_document_answer_reads_the_value_asked() -> None:
    plan = f'r1 = call {PAGE.name}(page="Rate limits")\ndone answer="the limit is in r1"'
    goal = "According to the documentation, how many requests per minute does the Pro plan allow on Rate limits?"

    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[PAGE], inputs=read_goal(goal, TODAY))

    assert checked.ok, checked.findings
    assert checked.program is not None
    observe, done = checked.program.ops[-2], checked.program.ops[-1]
    assert isinstance(observe, ObserveOp) and observe.question.of is not None and observe.question.of.name == "r1"
    assert isinstance(done, DoneOp) and done.answer.text == "the limit is in {" + observe.bind + "}"


def test_a_request_to_read_the_page_keeps_the_document() -> None:
    plan = f'r1 = call {PAGE.name}(page="Refunds")\ndone answer="{{r1}}"'
    goal = "Show me the page about Refunds."

    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[PAGE], inputs=read_goal(goal, TODAY))

    assert checked.program is not None and not any(isinstance(op, ObserveOp) for op in checked.program.ops)


BOOK = make_capability(key=make_key(entity="Book"), params=(make_param("book_id"),),
                       output=OutputSchema(schema_={"type": "object", "properties": {
                           "title": {"type": "string"}, "copies": {"type": "integer"},
                           "available": {"type": "integer"}, "shelf_count": {"type": "integer"}}}))


def test_asked_fields_of_the_same_record_are_added() -> None:
    goal = "How many copies of Dune are available right now at the library?"
    plan = f'r1 = call {BOOK.name}(book_id="dune")\ndone answer="{{r1.copies}} copies"'

    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[BOOK], inputs=read_goal(goal, TODAY))

    assert checked.ok, checked.findings
    assert checked.program is not None
    done = checked.program.ops[-1]
    assert isinstance(done, DoneOp) and done.answer.text == "{r1.copies} copies {r1.available}"


def test_the_counted_noun_is_not_added_beside_the_asked_value() -> None:
    goal = "How many copies of Dune are available right now at the library?"
    plan = f'r1 = call {BOOK.name}(book_id="dune")\ndone answer="{{r1.available}} available"'

    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[BOOK], inputs=read_goal(goal, TODAY))

    assert checked.program is not None
    done = checked.program.ops[-1]
    assert isinstance(done, DoneOp) and done.answer.text == "{r1.available} available"


def test_a_question_that_repeats_the_goal_is_dropped() -> None:
    goal = "How many copies of Dune are available right now at the city library (http://127.0.0.1:8/)?"
    plan = (f'r1 = call {BOOK.name}(book_id="dune")\nif r1.copies > 0:\n'
            '  pause clarification "How many copies of Dune are available right now at the city library?"\n'
            'done answer="{r1.available}"')

    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[BOOK], inputs=read_goal(goal, TODAY))

    assert checked.ok, checked.findings
    assert checked.program is not None and [op.type for op in checked.program.ops] == ["call", "done"]


def test_a_pause_that_states_results_is_the_answer_and_dot_contains_reads() -> None:
    goal = "Is the Dune book available at the library?"
    plan = (f'r1 = call {BOOK.name}(book_id="dune")\nif r1.title.contains == "Dune":\n'
            '  pause clarification "Dune has {r1.available} copies available."\n'
            'done answer="{r1.available}"')

    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[BOOK], inputs=read_goal(goal, TODAY))

    assert checked.ok, checked.findings
    assert checked.program is not None
    branch = checked.program.ops[1]
    assert branch.type == "if" and branch.cond.op == "contains"
    assert [op.type for op in branch.then] == ["done"]


def test_a_single_chosen_record_has_no_items() -> None:
    from hydra_aci.core.plan.shapes import repair_path

    record = {"type": "object", "properties": {"id": {"type": "string"}, "price": {"type": "number"}}}

    assert repair_path(record, ("items", 0, "id")) == ("id",)


def test_branches_and_loops_are_offered_only_when_the_goal_states_them() -> None:
    from hydra_aci.core.plan.grammar import control_flow, plan_grammar

    assert control_flow("What does the mug cost, and is it in stock?") == (False, False)
    assert control_flow("Book it if it costs less than CHF 100; cancel all my other bookings.") == (True, True)
    plain = plan_grammar([BOOK], branches=False, loops=False)
    assert "ifblock" not in plain.splitlines()[1] and "forblock" not in plain.splitlines()[1]


PRODUCTS = make_capability(key=make_key(entity="Product"), params=(),
                           output=OutputSchema(schema_={"type": "object", "properties": {"items": {
                               "type": "array", "items": {"type": "object", "properties": {
                                   "name": {"type": "string"}, "price": {"type": "number"}}}}}}))


def test_a_named_thing_is_chosen_from_the_rows() -> None:
    goal = "What does the Aurora Ceramic Mug cost at the shop?"
    plan = f'r1 = call {PRODUCTS.name}()\ndone answer="{{r1.items[0].price}}"'

    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[PRODUCTS], inputs=read_goal(goal, TODAY))

    assert checked.ok, checked.findings
    assert checked.program is not None
    observe, done = checked.program.ops[-2], checked.program.ops[-1]
    assert isinstance(observe, ObserveOp) and observe.question.of is not None
    assert observe.question.of.path == ("items",)
    assert isinstance(done, DoneOp) and done.answer.text == "{" + observe.bind + ".price}"


STOCKLESS = make_capability(key=make_key(verb=OperationVerb.LIST, entity="Product"), params=(),
                            output=OutputSchema(schema_={"type": "object", "properties": {"items": {
                                "type": "array", "items": {"type": "object", "properties": {
                                    "id": {"type": "string"}, "name": {"type": "string"},
                                    "price": {"type": "number"}}}}}}))
DETAIL = make_capability(key=make_key(verb=OperationVerb.GET, entity="Product"),
                         params=(make_param("id", policy=SourcePolicy.PAGE_OPTION),),
                         output=OutputSchema(schema_={"type": "object", "properties": {
                             "name": {"type": "string"}, "price": {"type": "number"},
                             "in_stock": {"type": "boolean"}}}))


def test_a_field_the_list_lacks_is_read_from_the_record() -> None:
    goal = "What does the Aurora Ceramic Mug cost, and is it in stock?"
    plan = f'r1 = call {STOCKLESS.name}()\ndone answer="{{r1.items[0].price}}"'

    checked = HydraPlanCompiler(today=TODAY).compile(plan, shortlist=[STOCKLESS, DETAIL],
                                                     inputs=read_goal(goal, TODAY))

    assert checked.ok, checked.findings
    assert checked.program is not None
    call, done = checked.program.ops[-2], checked.program.ops[-1]
    assert call.type == "call" and call.cap == DETAIL.id and call.args["id"].path == ("id",)
    assert isinstance(done, DoneOp) and done.answer.text.endswith("{" + call.bind + ".in_stock}")
