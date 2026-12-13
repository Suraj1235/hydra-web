"""The wall fallback asked about a DOCUMENT and the driver rightly said NONE.

MEASURED on OB01, driver present:

    _propose_api_url(goal, "https://sec.gov") -> NONE   (3/3, twice over)

while the SAME driver, asked "the public key-free SEC EDGAR API endpoint that
returns Apple's reported annual revenue", answered

    https://data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/Revenues.json

twice running -- right host, right CIK. So it KNOWS the endpoint and was
declining for a reason.

The reason is OB01's goal text:

    "In Apple's most recent 10-K filing on sec.gov, what were total net sales
     for the fiscal year, and are the figures in the statement presented in
     thousands or millions?"

That describes a DOCUMENT. No API reproduces a filing's presentation scale, so
"I know of no endpoint answering this" is correct reasoning about the wrong
question -- and Hydra lost the half that `data.sec.gov` serves perfectly
(measured through its own ladder: `method=api status=200`, FY2023
val=383,285,000,000 = $383,285 millions).

Goals name pages, filings and tables constantly while an API serves data, so
this is the general shape rather than one class's quirk.

A/B'd 3x per variant before shipping:

    baseline                                    0/3 usable
    + "answer about the DATA, not the document" 3/3
    + "prefer the site's own api"               3/3
    + both                                      3/3

A FIRST attempt -- "answering part of it is enough", on the theory that the
multi-part goal was the blocker -- was ALSO measured, and it is the baseline
above: 0/3. It was reverted rather than kept as a plausible-sounding extra,
because a clause that cannot be shown to change an outcome is not a fix.
"""
from __future__ import annotations

import importlib

import pytest

orch = importlib.import_module("hydra_aci.runtime.orchestrator")

OB01_GOAL = (
    "In Apple's most recent 10-K filing on sec.gov, what were total net sales "
    "for the fiscal year, and are the figures in the statement presented in "
    "thousands or millions?"
)
WALLED = "https://sec.gov"


class _Runtime:
    """The real method, bound to a stand-in that captures the prompt."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.prompts: list[str] = []
        self.sdk = None

    _propose_api_url = orch.HydraOrchestrator._propose_api_url


@pytest.fixture
def patched(monkeypatch):
    def _make(reply: str):
        runtime = _Runtime(reply)

        async def _call(prompt, **_kwargs):
            runtime.prompts.append(prompt)
            return runtime.reply

        import hydra_aci.llm_policy as llm_policy

        monkeypatch.setattr(llm_policy, "async_call_llm", _call)
        return runtime

    return _make


@pytest.mark.asyncio
async def test_the_request_separates_the_data_from_the_document(patched):
    """THE FIX, and the only clause measured to change the outcome."""
    runtime = patched("https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json")

    await runtime._propose_api_url(OB01_GOAL, WALLED)

    asked = runtime.prompts[0].lower()
    assert "data, not the document" in asked, runtime.prompts[0]


@pytest.mark.asyncio
async def test_the_goal_and_the_wall_are_still_both_stated(patched):
    runtime = patched("NONE")

    await runtime._propose_api_url(OB01_GOAL, WALLED)

    assert OB01_GOAL in runtime.prompts[0]
    assert WALLED in runtime.prompts[0]


@pytest.mark.asyncio
async def test_a_url_reply_is_returned_verbatim(patched):
    url = "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"

    assert await patched(url)._propose_api_url(OB01_GOAL, WALLED) == url


@pytest.mark.asyncio
async def test_none_is_still_honoured(patched):
    """A model that genuinely knows no endpoint must still be able to say so --
    inventing a plausible URL is the failure this whole path exists to avoid."""
    assert await patched("NONE")._propose_api_url(OB01_GOAL, WALLED) is None


@pytest.mark.asyncio
async def test_prose_around_the_url_is_tolerated(patched):
    runtime = patched(
        "Sure -- try https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json here."
    )

    assert (
        await runtime._propose_api_url(OB01_GOAL, WALLED)
        == "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"
    )


def test_the_payload_is_still_checked_before_it_is_used():
    """Loosening what may be PROPOSED does not loosen what may be BELIEVED: a
    payload carrying none of the value kinds the goal seeks is still refused,
    so a wrong proposal cannot become a confident wrong answer."""
    assert orch._api_payload_answers({"error": "not found"}, OB01_GOAL) is False
    assert (
        orch._api_payload_answers(
            {"units": {"USD": [{"fy": 2023, "val": 383285000000, "form": "10-K"}]}},
            OB01_GOAL,
        )
        is True
    )
