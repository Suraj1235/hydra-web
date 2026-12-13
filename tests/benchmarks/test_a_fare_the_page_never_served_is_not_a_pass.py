"""C10/C11 were VACUOUS on fabrication: an invented fare passed with nothing retrieved.

Both verifiers claim to be "fabrication-proof" -- a fare must appear "in the
captured content as well as the answer". They built the haystack as

    content = extract_text(run) + " " + answer

so the answer was always inside the content, and the second `has_price` conjunct
could never fail independently of the first. An INVENTED "$199 nonstop Delta"
with ZERO retrieved content scored a genuine pass; the fabrication guard these
verifiers exist to provide was never enforced. (Council 2026-08-21: "C10/C11
fabrication-proof verifiers are VACUOUS".)

The rule now: the price is grounded ONLY if the RETRIEVED content -- the answer
excluded -- carries a currency-marked price AND carries the very figure the
answer states. A fare the page never served is not a pass.
"""
from __future__ import annotations

import pytest

from benchmarks.realsite_board import verify_c10, verify_c11

_BROWSED = [{"action": a, "status": "success"} for a in ("type", "click", "click")]


def _run(retrieved: str) -> dict:
    """>=3 successful browser steps, and exactly `retrieved` as page content."""
    trace = list(_BROWSED)
    if retrieved:
        trace.append({"action": "extract_content", "status": "success",
                      "result": {"content": retrieved}})
    return {"status": "completed", "trace": trace, "steps": len(trace)}


@pytest.mark.asyncio
async def test_c10_an_invented_fare_with_nothing_retrieved_is_not_a_pass() -> None:
    answer = "Cheapest fare found: $199 nonstop on Delta, departing 9:05 AM"
    ok, evidence = await verify_c10(answer, _run(""))
    assert ok is False, f"a fare the page never served passed: {evidence}"
    assert "has_price=False" in evidence


@pytest.mark.asyncio
async def test_c11_an_invented_price_with_nothing_retrieved_is_not_a_pass() -> None:
    answer = "Section 114 tickets from $75.00 for the arena tour"
    ok, evidence = await verify_c11(answer, _run(""))
    assert ok is False, f"a price the page never served passed: {evidence}"
    assert "has_price=False" in evidence


@pytest.mark.asyncio
async def test_c10_a_page_with_a_different_price_does_not_ground_the_answers_figure() -> None:
    """The retrieved content has A price, just not the one the answer states."""
    answer = "Cheapest fare found: $199 nonstop on Delta"
    ok, evidence = await verify_c10(answer, _run("Delta nonstop fares from $412 · 1 stop from $388"))
    assert ok is False, evidence
    assert "has_price=False" in evidence


@pytest.mark.asyncio
async def test_c10_a_fare_the_page_did_serve_still_passes() -> None:
    answer = "Cheapest fare found: $178 (American, nonstop)"
    ok, evidence = await verify_c10(answer, _run("American · nonstop · Cheapest from $178"))
    assert ok is True, evidence


@pytest.mark.asyncio
async def test_c10_a_thousands_separator_is_not_a_different_figure() -> None:
    """The page renders ₹16,975; the same figure in either spelling is grounded."""
    answer = "Cheapest fare found: ₹16975 on American, nonstop"
    ok, evidence = await verify_c10(answer, _run("American nonstop ₹16,975 one-way"))
    assert ok is True, evidence


@pytest.mark.asyncio
async def test_c11_a_price_the_page_did_serve_still_passes() -> None:
    answer = "Section A costs $75.00 including fees"
    ok, evidence = await verify_c11(
        answer, _run("Arena tour seating section A tickets from $75.00 plus fees"))
    assert ok is True, evidence
