"""The API answered with real, on-topic, right-host data from 2011.

MEASURED on OB01. The driver proposes
`data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/SalesRevenueNet.json`
-- a concept whose own payload label reads "Revenue, Net (Deprecated
2018-01-31)". Fetched live:

    STALE  SalesRevenueNet ......... newest year in payload 2018
    LIVE   RevenueFromContract... .. newest year in payload 2026 (holds 383,285,000,000)

and the run answered "total net sales for the fiscal year 2011 were
108,249,000,000 USD" to a goal asking about the MOST RECENT fiscal year. That
is worse than the honest "the page was blocked" it replaced, which is why the
change that exposed it was reverted.

THE PROMPT ROUTE IS CLOSED, measured: adding "pick the endpoint that is still
maintained -- not one marked deprecated, superseded or legacy" left the driver
proposing `SalesRevenueNet` 3/3, identical to the baseline. The model is
confidently wrong about which concept is current, so no wording fixes it.

But the DATA knows. A question about the current or most recent value cannot be
answered by a source whose newest figure is years old -- and that needs no list
of deprecated field names, just the newest year present compared against now.

Three properties keep it safe, because a wrong rejection costs the answer:

  * it applies ONLY to goals that ask for something current. A question about
    2011 revenue is answered perfectly by this payload.
  * it rejects only on POSITIVE evidence. A payload with no year at all -- most
    APIs -- can never be refused by it (checked live against
    api.stackexchange.com).
  * refusing returns the run to its honest walled result, never to a guess.
"""
from __future__ import annotations

import importlib
import json

import pytest

orch = importlib.import_module("hydra_aci.runtime.orchestrator")

CURRENT_GOAL = (
    "In Apple's most recent 10-K filing on sec.gov, what were total net sales "
    "for the fiscal year?"
)
HISTORICAL_GOAL = "What were Apple's total net sales in fiscal year 2011?"

STALE_PAYLOAD = {
    "cik": 320193,
    "tag": "SalesRevenueNet",
    "label": "Revenue, Net (Deprecated 2018-01-31)",
    "units": {
        "USD": [
            {"fy": year, "end": f"{year}-09-30", "val": 100000000000 + year}
            for year in range(2006, 2019)
        ]
    },
}

LIVE_PAYLOAD = {
    "cik": 320193,
    "tag": "RevenueFromContractWithCustomerExcludingAssessedTax",
    "units": {
        "USD": [
            {"fy": year, "end": f"{year}-09-30", "val": 383285000000}
            for year in range(2016, 2027)
        ]
    },
}

NO_YEAR_PAYLOAD = {"items": [{"total_questions": 24371837, "api_revision": "abc123"}]}


@pytest.mark.parametrize(
    "goal",
    [
        CURRENT_GOAL,
        "What is the current total US national debt?",
        "What is the latest stable version of Python?",
        "How many people live in Tokyo as of the most recent estimate?",
    ],
)
def test_a_goal_asking_for_something_current_is_recognised(goal: str) -> None:
    assert orch._goal_wants_the_current(goal) is True


@pytest.mark.parametrize(
    "goal",
    [
        HISTORICAL_GOAL,
        "What were Apple's net sales in 2011?",
        "Which company had the largest IPO of 2012?",
    ],
)
def test_a_historical_goal_is_not_recency_seeking(goal: str) -> None:
    assert orch._goal_wants_the_current(goal) is False


def test_a_source_that_stops_years_ago_cannot_answer_a_current_question():
    """THE DEFECT: this payload produced 'fiscal year 2011' for a 'most recent'
    goal."""
    assert (
        orch._payload_is_too_stale_for(STALE_PAYLOAD, CURRENT_GOAL, now_year=2026)
        is True
    )


def test_the_live_source_is_accepted():
    assert (
        orch._payload_is_too_stale_for(LIVE_PAYLOAD, CURRENT_GOAL, now_year=2026)
        is False
    )


def test_the_same_stale_source_answers_a_historical_question_perfectly():
    """Rejecting it outright would break the questions it is RIGHT for."""
    assert (
        orch._payload_is_too_stale_for(STALE_PAYLOAD, HISTORICAL_GOAL, now_year=2026)
        is False
    )


def test_a_payload_carrying_no_year_is_never_refused():
    """Most APIs return no date at all -- measured live on
    api.stackexchange.com. Only POSITIVE evidence of staleness may reject."""
    assert (
        orch._payload_is_too_stale_for(NO_YEAR_PAYLOAD, CURRENT_GOAL, now_year=2026)
        is False
    )


def test_a_source_lagging_a_year_or_two_is_still_good_enough():
    """Real data lags. A census or filing figure from two years ago IS the most
    recent one, and refusing it would lose answers that are correct."""
    lagging = {"units": {"USD": [{"fy": 2024, "end": "2024-09-28", "val": 391035000000}]}}

    assert orch._payload_is_too_stale_for(lagging, CURRENT_GOAL, now_year=2026) is False


def test_a_string_payload_is_handled_too():
    """The fallback hands JSON around as text in places; the check must not
    depend on having a parsed dict."""
    assert (
        orch._payload_is_too_stale_for(json.dumps(STALE_PAYLOAD), CURRENT_GOAL, now_year=2026)
        is True
    )


def test_the_default_year_path_actually_runs():
    """Every other test passes `now_year` explicitly, so the branch that reads
    the clock was never executed -- and it referenced an unimported name. A
    test that never runs the code it protects proves nothing."""
    ancient = {"units": {"USD": [{"fy": 1999, "val": 1}]}}

    assert orch._payload_is_too_stale_for(ancient, CURRENT_GOAL) is True
    assert orch._payload_is_too_stale_for(NO_YEAR_PAYLOAD, CURRENT_GOAL) is False


def test_an_empty_payload_is_not_stale_it_is_empty():
    """`_api_payload_answers` already owns emptiness; this must not duplicate
    that judgement or return a second opinion on it."""
    assert orch._payload_is_too_stale_for(None, CURRENT_GOAL, now_year=2026) is False
    assert orch._payload_is_too_stale_for({}, CURRENT_GOAL, now_year=2026) is False
