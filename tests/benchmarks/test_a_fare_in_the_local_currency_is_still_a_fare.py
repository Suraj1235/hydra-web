"""C10 INSTRUMENT DEFECT: a correct fare answered in rupees scored zero.

``verify_c10`` asked ``re.search(r"\\$\\s?\\d", ...)`` -- the DOLLAR SIGN,
literally, and nothing else. The goal it grades says only "state the cheapest
fare found"; it never asks for USD, and it cannot, because which currency Google
Flights renders is a property of the egress IP and not of the run.

MEASURED on board r5 (2026-08-13), the two runs this file is built from. They
took the IDENTICAL eight-action route to the IDENTICAL flight -- American, JFK
-> LAX, one-way, Thu Sep 3 2026, results sorted by price -- and differed only in
what the site printed::

    baseline 7bac5fa  "**Cheapest fare found: $178**"         -> correct=True
    head     14de952  "**Cheapest fare found: ₹16,975**"      -> correct=False

₹16,975 is $178 at ~95 INR/USD. A completely correct run scored zero for
answering in the currency the page served it, and it would keep doing so on
every board run from this egress -- manufacturing a phantom capability
regression that no amount of work on Hydra could ever fix.

WHAT IS DELIBERATELY NOT LOOSENED. Everything that makes this verifier
fabrication-proof stays: a flight-domain signal, the answer's price figure in
the RETRIEVED content (so the figure came from the site, not the model's
imagination -- enforced since 2026-09, see the last test), and >=3 successful
browser steps. The only change here is WHICH currency marks count as a price.
A bare number is still not a price -- an unmarked "16975" could be a distance,
a flight number or a fabrication.
"""
from __future__ import annotations

import pytest

from benchmarks.realsite_board import verify_c10

HEAD_ANSWER = (
    "**Cheapest fare found: ₹16,975** (Google Flights, JFK → LAX, "
    "one-way, Thu Sep 3, 2026, results sorted by price).\n\n"
    "- **Airline:** American\n- **Departs:** 2:59 PM Thu, Sep 3 from JFK\n"
)
BASE_ANSWER = (
    "**Cheapest fare found: $178**\n\nDetails from the price-sorted Google "
    "Flights results (JFK → LAX, one-way, departing Thu, Sep 3, 2026):\n"
    "- **Price:** $178 (page also states \"Cheapest from $178\")\n"
    "- **Airline:** American\n"
)


def _run(answer: str, content: str) -> dict:
    """A run that genuinely browsed a fare: 5 successful browser actions, the
    last of which RETRIEVED `content`.

    The content lives in a trace step's `result.content` -- the place
    `extract_text` reads. An earlier version of this fixture put it under a
    `captured_content` key that nothing reads, and every pass in this file was
    riding on the answer-into-content concatenation instead (the hole the last
    test pinned). With that hole closed, a fixture that never retrieves the fare
    cannot pass, and must not.
    """
    return {
        "trace": [
            {"action": a, "status": "success"}
            for a in ("type", "click", "click", "semantic_extract")
        ] + [
            {"action": "extract_content", "status": "success",
             "result": {"content": content}},
        ],
        "answer": answer,
        "final_answer": answer,
    }


@pytest.mark.asyncio
async def test_the_rupee_fare_that_scored_zero_now_passes() -> None:
    ok, detail = await verify_c10(HEAD_ANSWER, _run(HEAD_ANSWER, HEAD_ANSWER))
    assert ok, f"a correct fare in the currency the site served must pass: {detail}"


@pytest.mark.asyncio
async def test_the_dollar_fare_still_passes() -> None:
    """The baseline behaviour is preserved, not replaced."""
    ok, detail = await verify_c10(BASE_ANSWER, _run(BASE_ANSWER, BASE_ANSWER))
    assert ok, detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        "Cheapest fare found: €149 (Lufthansa, nonstop)",
        "Cheapest fare found: £129 (British Airways, 1 stop)",
        "Cheapest fare found: INR 16,975 on American (nonstop)",
        "Cheapest fare found: Rs. 16,975 on American (nonstop)",
        "Cheapest fare found: USD 178 on American (nonstop)",
    ],
)
async def test_the_common_currencies_a_real_egress_gets(answer: str) -> None:
    ok, detail = await verify_c10(answer, _run(answer, answer))
    assert ok, detail


@pytest.mark.asyncio
async def test_a_bare_number_is_still_not_a_price() -> None:
    """The fabrication guard is untouched: a price needs a currency mark."""
    answer = "Cheapest fare found: 16975 on American, nonstop, departing Sep 3"
    ok, _ = await verify_c10(answer, _run(answer, answer))
    assert not ok, "an unmarked number could be a distance or a flight number"


@pytest.mark.asyncio
async def test_the_content_check_is_now_enforced() -> None:
    """THE HOLE THIS TEST USED TO PIN IS CLOSED.

    Until 2026-09 ``content`` was built as ``extract_text(run_result) + " " +
    answer``, so the answer's own price was always inside the haystack and the
    "price in the captured content too" test could never fail independently.
    This test recorded that hole open, with instructions to invert it when the
    concatenation was fixed. It was (see
    test_a_fare_the_page_never_served_is_not_a_pass.py): the price is now
    grounded on the RETRIEVED content alone, so a fare the page never served
    fails -- in ANY currency, which is what keeps the currency fix and the
    fabrication guard from being at odds.
    """
    answer = "Cheapest fare found: ₹16,975 on American, nonstop"
    run = _run(answer, "airline results page with no fare on it, nonstop, depart")
    ok, detail = await verify_c10(answer, run)
    assert not ok, f"a fare absent from the retrieved content passed: {detail}"


@pytest.mark.asyncio
async def test_a_run_that_did_not_browse_is_still_rejected() -> None:
    answer = "Cheapest fare found: ₹16,975 on American, nonstop"
    run = {
        "trace": [{"action": "click", "status": "success"}],
        "answer": answer,
        "captured_content": answer,
    }
    ok, _ = await verify_c10(answer, run)
    assert not ok, "fewer than 3 successful browser steps is not a browsed fare"
