"""A 35k JSON payload came back as the run's answer, verbatim.

MEASURED on OB01 while the wall route was being traced: the api hop served
`data.sec.gov`'s companyconcept payload, synthesis declined, and the run
answered

    {"cik": 320193, "taxonomy": "us-gaap", "tag": "SalesRevenueNet",
     "label": "Revenue, Net (Deprecated 2018-01-31)", "description": "Total
     revenue from sale of goods and services rend...

`_is_dump_answer` DOES recognise that -- it is far past
`_STATED_ANSWER_MAX_CHARS`. The leak is one line at the call site:

    fallback_text = _finalize_answer(fallback_text, goal) or fallback_text

`_finalize_answer` returns None for TWO different situations, and its own
docstring only names one of them:

    * the text is not a dump                      -> keep it   (correct)
    * the text IS a dump and compression failed   -> keep it   (hands back a dump)

`or fallback_text` cannot tell them apart, so an uncompressible dump survives as
the final answer. That is the same "one return value, two meanings" shape as
`_finalize_answer`'s own history of being checked for change rather than for
outcome.

Scoped deliberately to this call site. `_guard_run_answer` shares the pattern,
but blanking uncompressible dumps there would change the answer of ANY run that
ends on one, and a change that broad needs its own measurement -- the last gate
fix attempted in this area made answers worse, not better.

Nothing is invented in place of the dump: an empty answer is what the run
honestly has, and `_run_came_back_empty` then reports `no_answer_found` instead
of dressing a payload up as a reply.
"""
from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

import pytest

orch = importlib.import_module("hydra_aci.runtime.orchestrator")

GOAL = (
    "In Apple's most recent 10-K filing on sec.gov, what were total net sales "
    "for the fiscal year, and are the figures in the statement presented in "
    "thousands or millions?"
)

#: The shape data.sec.gov actually returns, padded past the stated-answer cap
#: exactly as the live 35,241-char payload is.
SEC_DUMP = json.dumps(
    {
        "cik": 320193,
        "taxonomy": "us-gaap",
        "tag": "SalesRevenueNet",
        "label": "Revenue, Net (Deprecated 2018-01-31)",
        "units": {
            "USD": [
                {"fy": 2011 + i, "val": 108249000000 + i, "form": "10-K", "frame": f"CY{2011 + i}"}
                for i in range(120)
            ]
        },
    }
)


def _served(content: str) -> dict:
    return {
        "tool": "read_web_page",
        "status": "success",
        "success": True,
        "executed": True,
        "synthetic": False,
        "args": {"url": "https://data.sec.gov/api/xbrl/companyconcept.json"},
        "content": content,
    }


class _Runtime:
    _run_result_from_api_fallback = orch.HydraOrchestrator._run_result_from_api_fallback

    def __init__(self, synthesized: str | None) -> None:
        self.synthesized = synthesized
        self.sdk = SimpleNamespace(vault=None)

    async def _synthesize_answer_from_evidence(self, _goal, _history):
        return self.synthesized


async def _run(synthesized, served_content, walled_answer=""):
    return await _Runtime(synthesized)._run_result_from_api_fallback(
        SimpleNamespace(target="https://sec.gov"),
        GOAL,
        _served(served_content),
        {
            "status": "completed",
            "stop_reason": "no_answer_found",
            "steps": 1,
            "answer": walled_answer,
            "results": [],
        },
    )


def test_the_payload_really_is_recognised_as_a_dump():
    """Pins that the detector was never the problem -- the call site was."""
    assert orch._is_dump_answer(SEC_DUMP) is True
    assert orch._finalize_answer(SEC_DUMP, GOAL) is None


@pytest.mark.asyncio
async def test_an_uncompressible_dump_is_not_handed_back_as_the_answer():
    """THE DEFECT."""
    out = await _run(synthesized=None, served_content=SEC_DUMP)

    assert out["answer"] != SEC_DUMP
    assert not orch._is_dump_answer(out["answer"]), out["answer"][:200]


@pytest.mark.asyncio
async def test_nothing_is_invented_to_replace_it():
    """Silence beats invention: the run reports what it honestly has rather
    than dressing a payload up as a reply."""
    out = await _run(synthesized=None, served_content=SEC_DUMP)

    assert str(out["answer"]).strip() == ""
    assert out["stop_reason"] == "no_answer_found"


@pytest.mark.asyncio
async def test_a_compressible_dump_still_yields_its_values():
    """The compressor is the whole point of the path and must keep working: a
    page dump carrying the sought values is reduced to those lines, not blanked.
    """
    page = "\n".join(
        [
            "Apple Inc CONSOLIDATED STATEMENTS OF OPERATIONS",
            "(In millions, except number of shares)",
            "Total net sales $ 383,285",
            "Year ended September 30, 2023",
            "Shares used in computing earnings per share 15,812,547",
        ]
        + [f"Segment commentary paragraph number {i} with no figures in it." for i in range(400)]
    )

    out = await _run(synthesized=None, served_content=page)

    assert "383,285" in str(out["answer"])
    assert not orch._is_dump_answer(out["answer"])


@pytest.mark.asyncio
async def test_a_short_stated_payload_is_left_alone():
    """Not every served body is a dump; a brief one is already an answer."""
    out = await _run(synthesized=None, served_content="Total net sales were $383,285 million.")

    assert out["answer"] == "Total net sales were $383,285 million."


@pytest.mark.asyncio
async def test_the_runs_own_answer_still_outranks_served_content():
    """The R12 regression this must not reintroduce."""
    composed = "Chrome holds 68.22 % and Safari 16.47 % of the browser market."

    out = await _run(synthesized=None, served_content=SEC_DUMP, walled_answer=composed)

    assert out["answer"] == composed


@pytest.mark.asyncio
async def test_a_synthesized_answer_always_wins():
    out = await _run(
        synthesized="Apple's total net sales were $383,285 million in FY2023.",
        served_content=SEC_DUMP,
    )

    assert "383,285 million" in str(out["answer"])
