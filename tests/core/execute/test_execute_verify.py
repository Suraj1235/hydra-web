"""Verdicts: passed, failed or unsure (§14.5, §13.5.11), never rounded up."""

from __future__ import annotations

import pytest

from execute_support import element, page, snapshot
from hydra_aci.core.execute import HydraVerifier, echo_contradictions, resolve_expectation
from hydra_aci.core.ports import BoundArg, CapturedRequest, FetchResponse, Observation, VerifyContext
from hydra_aci.core.schema import (Expectation, ParamRef, PredicateOp, SecretRef, ShapePredicate, SourcePolicy,
                                   ValuePredicate, Verdict)
from hydra_aci.core.testing import make_param

verifier = HydraVerifier()


def reply(body: bytes, status: int = 200) -> VerifyContext:
    return VerifyContext(response=FetchResponse(status=status, url="https://shop.example/api/x",
                                                headers={"content-type": "application/json"}, body=body))


@pytest.mark.asyncio
@pytest.mark.parametrize(("expect", "context", "verdict"), [
    (Expectation(response=ShapePredicate(status=(200,))), reply(b"{}"), Verdict.PASSED),
    (Expectation(response=ShapePredicate(status=(200,))), reply(b"{}", 422), Verdict.FAILED),
    (Expectation(response=ShapePredicate(status=(200,))), reply(b'{"error": "nope", "success": false}'),
     Verdict.FAILED),
    (Expectation(response=ShapePredicate(path="$.id", predicate=ValuePredicate(expected="a"))),
     reply(b'{"id": "a"}'), Verdict.PASSED),
    (Expectation(response=ShapePredicate(path="$.id", predicate=ValuePredicate(expected="00123"))),
     reply(b'{"id": 123}'), Verdict.PASSED),
    (Expectation(response=ShapePredicate(path="$.id", predicate=ValuePredicate(expected="00123"))),
     reply(b'{"id": "123"}'), Verdict.FAILED),
    (Expectation(response=ShapePredicate(path="$.items[*].id")), reply(b'{"items": []}'), Verdict.PASSED),
    (Expectation(response=ShapePredicate(path="$.total")), reply(b'{"items": []}'), Verdict.FAILED),
    (Expectation(response=ShapePredicate(path="$.id")), reply(b"not json"), Verdict.UNSURE),
    (Expectation(text="it worked"), reply(b"{}"), Verdict.UNSURE),
    (Expectation(element=element("button", "Buy")), VerifyContext(), Verdict.UNSURE),
    (Expectation(value=ValuePredicate(expected="London")),
     VerifyContext(observation=Observation(kind="value", value="london ")), Verdict.PASSED),
])
async def test_each_exact_part_gives_one_of_three_verdicts(expect: Expectation, context: VerifyContext,
                                                           verdict: Verdict) -> None:
    """EXE-48/53."""

    result = await verifier.check(expect, context)
    assert result.verdict is verdict, result.detail


@pytest.mark.asyncio
async def test_what_was_already_true_before_the_act_proves_nothing() -> None:
    """A pre-existing banner never passes a step."""

    target = page(element("status", "Added to cart"))
    expect = Expectation(element=element("status", "Added to cart"))
    result = await verifier.check(expect, VerifyContext(page=target, before=target.snapshot_value))
    assert result.verdict is Verdict.UNSURE and "already true" in result.detail
    fresh = await verifier.check(expect, VerifyContext(page=target, before=snapshot()))
    assert fresh.verdict is Verdict.PASSED


@pytest.mark.asyncio
async def test_a_server_refusal_beats_what_the_page_shows() -> None:
    """EXE-26: the click looked fine and the server said 422."""

    target = page(element("status", "Added to cart"))
    refused = CapturedRequest(id="r1", method="POST", url="https://shop.example/cart", status=422)
    expect = Expectation(element=element("status", "Added to cart"))
    result = await verifier.check(expect, VerifyContext(page=target, requests=(refused,)))
    assert result.verdict is Verdict.FAILED and "422" in result.detail
    telemetry = CapturedRequest(id="r2", method="POST", url="https://shop.example/analytics/collect", status=500)
    third_party = CapturedRequest(id="r3", method="POST", url="https://ads.example/x", status=500)
    ok = await verifier.check(expect, VerifyContext(page=target, requests=(telemetry, third_party)))
    assert ok.verdict is Verdict.PASSED
    error_body = CapturedRequest(id="r4", method="POST", url="https://shop.example/cart", status=200,
                                 response_body=b'{"error": "out of stock", "success": false}')
    assert (await verifier.check(expect, VerifyContext(page=target, requests=(error_body,)))).verdict \
        is Verdict.FAILED


def test_references_resolve_to_bound_values_and_secrets_are_never_compared() -> None:
    args = {"city": BoundArg("London", SourcePolicy.GOAL), "code": BoundArg(None, SourcePolicy.PERSON_ASK,
                                                                           handle="secret:otp")}
    expect = Expectation(value=ValuePredicate(ref=ParamRef(name="city")), element=element("textbox", "City"))
    assert resolve_expectation(expect, args).value.expected == "London"
    hidden = Expectation(value=ValuePredicate(ref=SecretRef(handle="secret:otp")), element=element("textbox", "Code"))
    assert resolve_expectation(hidden, args).value.op is PredicateOp.NOT_EMPTY
    missing = Expectation(value=ValuePredicate(ref=ParamRef(name="other")), element=element("textbox", "City"))
    assert resolve_expectation(missing, args).value.ref is not None  # stays unresolved: unsure


@pytest.mark.parametrize(("rows", "asked", "contradicts"), [
    ([{"origin": "LHR"}, {"origin": "LGW"}], "LHR", True),
    ([{"origin": "London Heathrow (LHR)"}, {"origin": "LHR"}], "LHR", False),
    ([{"origin": "London"}, {"origin": "London"}], "LON", False),  # one other spelling everywhere: a mapping
    ([{"origin": "CDG"}, {"origin": "CDG"}], "LHR", True),  # codes: a mismatch is a mismatch
    ([{"date": "2027-01-12"}], "2027-03-05", True),
    ([{"date": "2027-03-05T08:00:00"}], "2027-03-05", False),
    ([{"price": 100}], "LHR", False),
])
def test_results_that_contradict_the_request_are_named(rows: list[dict[str, object]], asked: str,
                                                        contradicts: bool) -> None:
    name = "origin" if "date" not in rows[0] else "date"
    found = echo_contradictions(rows, [make_param(name)], {name: BoundArg(asked, SourcePolicy.GOAL)})
    assert bool(found) is contradicts, found


def test_free_text_and_bounds_are_not_echo_checked() -> None:
    rows = [{"q": "x", "max_price": 500}]
    args = {"q": BoundArg("mug", SourcePolicy.GOAL), "max_price": BoundArg(10, SourcePolicy.GOAL)}
    assert echo_contradictions(rows, [make_param("q"), make_param("max_price", "integer")], args) == []
