"""Answers completed from what a run read: bodies, record fields, totals, unit prices, other documents."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent / "spine"))

from spine_support import FakePlanner, World, call, done, lit, passed  # noqa: E402

from hydra_aci.core.completion import mismatched, unmet  # noqa: E402
from hydra_aci.core.filling import complete_answer, part_for_total  # noqa: E402
from hydra_aci.core.plan import HydraPlanCompiler  # noqa: E402
from hydra_aci.core.plan.parser import PlanSyntaxError, parse_plan  # noqa: E402
from hydra_aci.core.ports import ChooseReply, RunOptions  # noqa: E402
from hydra_aci.core.schema import (ObserveKind, ObserveOp, OperationVerb, OutputSchema, PlanProgram,  # noqa: E402
                                   RunStatus, VarRef)
from hydra_aci.core.spine.unit_price import asked_unit, per_unit  # noqa: E402
from hydra_aci.core.surfaces.answer import typed_answer  # noqa: E402
from hydra_aci.core.testing import FakeModelProvider  # noqa: E402
from hydra_aci.core.testing.factories import make_capability, make_key, make_param, make_timed  # noqa: E402


class Reader:
    """An extractor that answers by what the question names, from the span it is given."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.asked: list[tuple[str, str]] = []

    async def extract(self, span: str, schema: Mapping[str, Any], *, name: str) -> Any | None:
        self.asked.append((name, span))
        return next((v for k, v in self.answers.items() if name.startswith(k.replace("_", " "))), None)


def _list(entity: str) -> Any:
    return make_capability(key=make_key(verb=OperationVerb.LIST, entity=entity), params=())


def _rows(evidence: str, *rows: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [{k: make_timed(f"items[{i}].{k}", v, evidence=evidence) for k, v in row.items()}
            for i, row in enumerate(rows)]


async def _run(goal: str, capability: Any, rows: list[dict[str, Any]], answer: str,
               fields: tuple[tuple[str, str], ...], **extra: Any) -> tuple[Any, World]:
    plan = PlanProgram(ops=(call(capability, "r1"), done(answer)))
    world = World(planner=FakePlanner(plan), results={capability.id: [passed("ev_rows", *rows)]},
                  completion=unmet, fill=complete_answer, **extra)
    await world.add(capability)
    return await world.spine().run(goal, options=RunOptions(answer_fields=fields)), world


def _typed(result: Any, fields: tuple[tuple[str, str], ...]) -> dict[str, Any]:
    schema = {"properties": {n: {"type": t, **({"items": {"type": "object"}} if t == "array" else {})}
                             for n, t in fields}}
    return typed_answer(result.answer.values, schema, result.answer.text)


PARCELS = _list("Notice")
NOTICES = _rows("ev_rows", {"title": "Holiday hours", "sender": "Depot, 2026-03-01", "body": "Closed on Monday."},
                {"title": "Your parcel claim", "sender": "Claims desk, 2026-03-04",
                 "body": "Claim number PX-48213 was accepted. You need to do nothing further."})


@pytest.mark.asyncio
async def test_an_identifier_in_a_body_replaces_the_header_the_plan_took() -> None:
    fields = (("claim_number", "string"), ("sent_by", "string"))
    result, _ = await _run("What is the claim number for my parcel?", PARCELS, NOTICES,
                           "claim_number={r1.items[0].title} sent_by={r1.items[1].sender}", fields)

    assert _typed(result, fields)["claim_number"] == "PX-48213"
    assert result.status is RunStatus.VERIFIED


@pytest.mark.asyncio
async def test_a_field_the_reply_names_differently_is_read_by_the_extractor() -> None:
    pools = _list("Lane")
    reader = Reader(hourly_eur=14)
    rows = _rows("ev_rows", {"name": "North", "fee": 9.0}, {"name": "South", "fee": 14.0})
    fields = (("hourly_eur", "number"),)
    result, _ = await _run("What does the South lane cost per hour?", pools, rows,
                           "hourly_eur={r1.items[1].hourly_price}", fields, extractor=reader)

    assert _typed(result, fields) == {"hourly_eur": 14}
    assert result.status is RunStatus.VERIFIED
    assert "[not found" not in result.answer.text


@pytest.mark.asyncio
async def test_the_extractor_sees_every_row_when_they_fit() -> None:
    reader = Reader(hourly_eur=9)
    rows = _rows("ev_rows", {"name": "North", "fee": 9}, {"name": "Harbour", "fee": 14})
    result, _ = await _run("What does the North lane at Harbour Baths cost per hour?", _list("Lane"), rows,
                           "name={r1.items[0].name}", (("hourly_eur", "number"),), extractor=reader)

    assert "North" in reader.asked[0][1] and "Harbour" in reader.asked[0][1]
    assert _typed(result, (("hourly_eur", "number"),)) == {"hourly_eur": 9}


@pytest.mark.asyncio
async def test_a_value_no_record_states_is_left_missing() -> None:
    rows = _rows("ev_rows", {"name": "North", "fee": 9.0})
    result, _ = await _run("What does the North lane cost per hour?", _list("Lane"), rows,
                           "name={r1.items[0].name}", (("hourly_eur", "number"),), extractor=Reader(hourly_eur=77))

    assert result.status is RunStatus.PARTIAL


@pytest.mark.asyncio
async def test_a_total_is_never_one_of_the_listed_figures() -> None:
    fees = _list("Fee")
    rows = _rows("ev_rows", {"term": "spring", "fee": 40}, {"term": "autumn", "fee": 55})
    fields = (("fees", "array"), ("total_eur", "number"))
    result, _ = await _run("List my club fees and their total.", fees, rows,
                           "fees={r1.items} total_eur={r1.items}", fields)

    assert _typed(result, fields)["total_eur"] == 95
    values = [v for row in rows for v in row.values()]
    assert part_for_total("fees and their total", fields, values, "total_eur=40") == ["total_eur"]
    assert part_for_total("fees and their total", fields, values, "total_eur=95") == []
    assert part_for_total("what was the total of my last order", (("total_eur", "number"),), values,
                          "total_eur=40") == []


def test_a_label_before_a_list_names_no_single_figure() -> None:
    values = [make_timed("r1[0].fee", 40), make_timed("r1[1].fee", 55)]

    assert typed_answer(values, {"properties": {"sum": {"type": "number"}}}, "sum=40; 55") == {}
    assert typed_answer(values, {"properties": {"sum": {"type": "number"}}}, "sum=55") == {"sum": 55}


def test_an_identifier_question_answered_with_words_is_not_done() -> None:
    assert mismatched("What is my case number?", [make_timed("case", "Holiday hours")])
    assert not mismatched("What is my case number?", [make_timed("case", "QF-10293")])


def test_the_unit_price_ranks_offers_and_leaves_unclear_lists_alone() -> None:
    offers = [{"name": make_timed("name", "Sachet"), "price": make_timed("price", 3), "size": make_timed("size", "250 g")},
              {"name": make_timed("name", "Drum"), "price": make_timed("price", 18), "size": make_timed("size", "3 kg")}]

    assert asked_unit("Which rice has the lowest price per kilogram?") == ("kg", False)
    assert asked_unit("Which plan is cheapest per month?") is None
    assert per_unit("the cheapest rice per kg", offers) == ("price_per_kg", [12.0, 6.0], [1, 0])
    assert per_unit("the cheapest juice per litre", offers) is None
    assert per_unit("the cheapest rice", offers) is None


@pytest.mark.asyncio
async def test_the_plan_takes_the_row_cheapest_per_unit_not_cheapest() -> None:
    rows = _rows("ev_rows", {"name": "Sachet", "price": 3, "weight_g": 250},
                 {"name": "Drum", "price": 18, "weight_g": 3000})
    result, _ = await _run("Which detergent has the lowest price per kilogram?", _list("Offer"), rows,
                           "plan={r1.items[0].name}", (("plan", "string"),))

    assert _typed(result, (("plan", "string"),)) == {"plan": "Drum"}


@pytest.mark.asyncio
async def test_a_value_the_opened_document_lacks_is_read_from_another_one() -> None:
    guide = make_capability(
        key=make_key(verb=OperationVerb.GET, entity="Guide"),
        params=(make_param("chapter", enum=["Fees", "Opening times", "Lockers"]),))
    plan = PlanProgram(ops=(call(guide, "r1", chapter=lit("Fees")),
                            ObserveOp(question=ObserveKind(expect="integer", of=VarRef(name="r1")), bind="r2"),
                            done("lockers={r2}")))
    pages = [passed("ev_a", values={"text": make_timed("text", "Adults pay 8 and children pay 5 to get in.\n" * 4,
                                                       evidence="ev_a")}),
             passed("ev_b", values={"text": make_timed("text", "There are 120 lockers.\nThey take coins.",
                                                       evidence="ev_b")})]
    world = World(planner=FakePlanner(plan), results={guide.id: pages},
                  model=FakeModelProvider(choices=[ChooseReply(choice="d1")]), extractor=Reader(How_many=120))
    await world.add(guide)

    result = await world.spine().run("How many lockers are there at the baths?")

    assert [v.value for v in result.answer.values] == [120]
    assert world.executor.calls[-1][1]["chapter"].value == "Lockers"


def test_a_plan_that_adds_up_is_told_how_to_ask_for_a_sum() -> None:
    with pytest.raises(PlanSyntaxError, match="observe r1 : total"):
        parse_plan('r1 = call list_fees()\nsum = 0\ndone answer="{sum}"')


def test_a_field_of_a_sum_is_read_as_the_sum() -> None:
    fees = make_capability(key=make_key(verb=OperationVerb.LIST, entity="Fee", site="club.example"), params=(),
                           output=OutputSchema(schema_={"type": "object", "properties": {"items": {"type": "array", "items": {
                               "type": "object", "properties": {"fee": {"type": "number"}}}}}}))
    checked = HydraPlanCompiler().compile(
        f'r1 = call {fees.name}()\nr2 = observe r1 : total "fees"\ndone answer="total={{r2.total}}"',
        shortlist=[fees], inputs={})

    assert checked.ok, checked.findings
    assert checked.program.ops[-1].answer.text == "total={r2}"
