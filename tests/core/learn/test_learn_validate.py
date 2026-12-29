"""A learned read is validated only when every bound field matches the page (§15.3, LRN-43..47)."""

from __future__ import annotations

from typing import Any

import pytest

from hydra_aci.core.learn.compare import page_shows
from hydra_aci.core.learn.validate import Validator
from hydra_aci.core.ports import StepResult
from hydra_aci.core.schema import (DescriptorState, HttpBinding, Method, OutputSchema, Scale, TimedValue, Trust,
                                   Verdict)
from hydra_aci.core.testing import make_capability, make_param, make_timed
from hydra_aci.core.testing.io import ScriptedExecutor
from learn_support import RESULT_TEXT, parts

pytestmark = pytest.mark.asyncio

PATHS = ("$.results[*].flight", "$.results[*].depart", "$.results[*].price_cents")
ROWS = [{"flight": "LX316", "depart": "07:00", "price_cents": 13000},
        {"flight": "BA713", "depart": "12:40", "price_cents": 15500}]


async def test_shown_values_are_found_per_item_in_any_common_format() -> None:
    assert page_shows(ROWS, {}, PATHS, RESULT_TEXT, scale=100).matched
    dated = page_shows([{"day": "2027-01-12", "total": 1234.5}], {}, ["$[*].day", "$[*].total"],
                       "Tue 12 January 2027 — total 1.234,50 €")
    assert dated.matched, dated.reason


@pytest.mark.parametrize(("rows", "why"), [
    ([{**ROWS[0], "price_cents": 12960}, ROWS[1]], "not shown"),  # a decoy field 0.3% off
    ([{**ROWS[0], "depart": "12:40"}, ROWS[1]], "not shown"),  # values from two different items
    ([ROWS[0]], "items came back"),  # fewer items than the page showed
    ([{"flight": "LX316"}, ROWS[1]], "lacks"),
])
async def test_a_decoy_or_mixed_up_field_is_refused(rows: list[dict[str, Any]], why: str) -> None:
    """LRN-44."""

    found = page_shows(rows, {}, PATHS, RESULT_TEXT, scale=100, expected_rows=2)
    assert not found.matched and why in found.reason


async def test_nothing_bound_means_nothing_validated() -> None:
    assert not page_shows(ROWS, {}, (), RESULT_TEXT).matched


def flight_command(**fields: Any):
    return make_capability(state=DescriptorState.CANDIDATE, trust=Trust.LEARNED, params=(make_param("date"),),
                           binding=HttpBinding(method=Method.GET, url="https://flights.example/api/search?date={date}"),
                           output=OutputSchema(schema_={"type": "object"}, source_paths=PATHS,
                                               scale=Scale(factor=100)), **fields)


def step_result(rows: list[dict[str, Any]], verdict: Verdict = Verdict.PASSED) -> StepResult:
    typed = tuple({k: make_timed(k, v) for k, v in row.items()} for row in rows)
    return StepResult(verdict, (), values={"date": TimedValue(name="date", value="2027-01-12", class_="price",
                                                             read_at=make_timed().read_at, evidence="ev_1")},
                      rows=typed)


async def test_a_matching_re_run_validates_and_stores_the_command() -> None:
    clock, store, ids = parts()
    command = flight_command()
    executor = ScriptedExecutor({command.id: [step_result(ROWS)]})
    validator = Validator(executor=executor, store=store, clock=clock, ids=ids)
    outcome = await validator.validate_read(command, {"date": "2027-01-12"}, RESULT_TEXT, expected_rows=2)
    assert outcome.passed, outcome.reason
    assert (await store.get_capability(command.id)).validation.state is DescriptorState.VALIDATED
    [run] = outcome.capability.validation.runs
    assert run.fresh_session and "2027" not in (run.params_digest or "")
    [(_, args, context)] = executor.calls
    assert context.page is None and not context.attended and args["date"].value == "2027-01-12"


async def test_a_re_run_that_does_not_match_stays_unvalidated_and_says_why() -> None:
    clock, store, ids = parts()
    command = flight_command()
    bad = [{**ROWS[0], "price_cents": 99900}, ROWS[1]]
    validator = Validator(executor=ScriptedExecutor({command.id: [step_result(bad)]}), store=store, clock=clock,
                          ids=ids)
    outcome = await validator.validate_read(command, {"date": "2027-01-12"}, RESULT_TEXT)
    assert not outcome.passed and "not shown" in outcome.reason
    assert outcome.capability.validation.state is DescriptorState.CANDIDATE


async def test_a_write_is_never_run_to_validate_it() -> None:
    from hydra_aci.core.schema import OperationVerb, SideEffect
    from hydra_aci.core.testing import make_key

    clock, store, ids = parts()
    command = make_capability(key=make_key(OperationVerb.CREATE, "Order", side_effect=SideEffect.REVERSIBLE),
                              state=DescriptorState.CANDIDATE)
    validator = Validator(executor=ScriptedExecutor(), store=store, clock=clock, ids=ids)
    outcome = await validator.validate_read(command, {}, "")
    assert not outcome.passed and "approved uses" in outcome.reason
    with pytest.raises(ValueError, match="never run"):
        await validator.run_fresh(command, {})
